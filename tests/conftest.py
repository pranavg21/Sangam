"""All database tests use a separate PostgreSQL database and scoped role."""

import time
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client
from django.utils import timezone
from psycopg import sql

from desk.management.commands.grant_runtime import grant
from desk.models import Credit, Membership, Organisation, Payer, Site
from desk.services import intake, ledger
from desk.services.base import workspace

TEST_OPS_ROLE = "sangam_ops_qa"
SOURCE_DB_NAME = settings.DATABASES["default"]["NAME"]


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker):
    """Grant roles only after pytest-django provisions a test database for a database test."""
    with django_db_blocker.unblock():
        assert settings.MODE == "test" and settings.TEST_ROLE != settings.RUNTIME_ROLE
        if connection.settings_dict["NAME"] == SOURCE_DB_NAME:
            pytest.fail("Refusing to grant roles outside Django's isolated test database.")
        with connection.cursor() as c:
            c.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [TEST_OPS_ROLE])
            if not c.fetchone():
                c.execute(
                    sql.SQL(
                        "CREATE ROLE {} NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                    ).format(sql.Identifier(TEST_OPS_ROLE))
                )
        grant(settings.TEST_ROLE)
        grant(TEST_OPS_ROLE, operations=True)


@contextmanager
def using_app():
    with connection.cursor() as c:
        c.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(settings.TEST_ROLE)))
    try:
        yield
    finally:
        with connection.cursor() as c:
            c.execute("RESET ROLE")


@contextmanager
def using_ops():
    with connection.cursor() as c:
        c.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(TEST_OPS_ROLE)))
    try:
        yield
    finally:
        with connection.cursor() as c:
            c.execute("RESET ROLE")


def mk_site(code):
    org = Organisation.objects.create(name="Org " + code)
    site = Site.objects.create(name="Site " + code, organisation=org, city="Pune", account="AC-10")
    d = SimpleNamespace(site=site)
    for label, role in (
        ("lead", "finance"),
        ("deputy", "finance"),
        ("boss", "finance"),
        ("accounts", "accounts"),
        ("billing", "billing"),
        ("read", "auditor"),
    ):
        u = get_user_model().objects.create_user(
            username=label + code, first_name=label.title(), last_name=code
        )
        setattr(d, label, Membership.objects.create(site=site, user=u, role=role))
    with workspace(site):
        d.payer = Payer.objects.create(site=site, code="PLY", name="Payer " + code)
        d.second = Payer.objects.create(site=site, code="ALT", name="Alternate " + code)
    return d


@pytest.fixture
def sites(transactional_db):
    return mk_site("A"), mk_site("B")


@pytest.fixture
def desk(sites):
    with using_app():
        yield sites[0]


@pytest.fixture
def desk2(sites):
    return sites[1]


@pytest.fixture
def current(desk):
    with workspace(desk.site, write=True):
        yield desk


def signed_in(m, *, csrf=False):
    c = Client(enforce_csrf_checks=csrf)
    c.force_login(m.user)
    s = c.session
    s.update(
        {
            "assignment": str(m.id),
            "role_version": m.version,
            "signed": int(time.time()),
            "verified": int(time.time()),
        }
    )
    s.save()
    return c


def date_for(age=0):
    return (timezone.localdate() - timedelta(days=age)).isoformat()


def row(code="1", *, claim=None, expected="32000", gross="30000", tax="3000", net="27000", **extra):
    data = {
        "line": "LN-" + code,
        "claim": claim or "CL-" + code,
        "kind": "initial",
        "expected": expected,
        "basis": "contract" if expected else "unknown",
        "evidence": "DOC-" + code,
        "gross": gross,
        "tax": tax,
        "adjustment": "0",
        "adjustment_type": "none",
        "prior_run": "",
        "prior_line": "",
        "net": net,
        "reason": "short",
    }
    data.update(extra)
    return data


def document(d, code="1", *, rows=None, age=0, payer=None, **fields):
    rows = rows or [row(code)]
    totals = {k: f"{sum(Decimal(x[k]) for x in rows):.2f}" for k in ("gross", "net")}
    doc = dict(
        ref="AD-" + code,
        payer=(payer or d.payer).id,
        decision=date_for(age + 1),
        received=date_for(age),
        source="DOC-" + code,
        count=str(len(rows)),
        **totals,
    )
    doc.update(fields)
    return doc, rows


def advice(d, code="1", *, actor=None, **kwargs):
    m = actor or d.billing
    fields, rows = document(d, code, **kwargs)
    return ledger.post(m, intake.make_preview(m, "advice", fields, rows))


def credit(d, amount="27000", code="1", age=0, payer=None, ref=None):
    fields = {"payer": (payer or d.payer).pk, "net": amount, "count": "1", "source": "BANK-" + code}
    rows = [
        dict(
            transaction="TX-" + code,
            posted=date_for(age),
            value_date=date_for(age),
            amount=amount,
            reference=ref or "AD-" + code,
        )
    ]
    item = ledger.post(d.accounts, intake.make_preview(d.accounts, "bank", fields, rows))
    return Credit.objects.get(pk=item.pk, site=d.site)


def match(d, c, line, n, actor=None):
    c.refresh_from_db()
    line.run.refresh_from_db()
    return ledger.allocate(
        actor or d.accounts, c.pk, line.pk, n, "MAP-1", c.version, line.run.version
    )


def cover(d, payer=None, older=30, newer=0):
    payer = payer or d.payer
    values = ledger.control_values(d.site, payer, date_for(older), date_for(newer))
    fields = {
        "payer": payer.id,
        "start": date_for(older),
        "end": date_for(newer),
        "evidence": "PROOF-2",
    }
    fields.update(
        {
            k: str(v) if k.endswith("count") else f"{Decimal(v) / 100:.2f}"
            for k, v in values.items()
            if k != "fingerprint"
        }
    )
    return ledger.coverage(d.accounts, fields)


def rule_data(d, **kwargs):
    return {
        "payer": d.payer.pk,
        "valid_from": date_for(365),
        "cutoff": "17:30",
        "scope": "allowance",
        "trigger": "advice",
        "checked": "yes",
        "alias": "AGR-100",
        "clause": "SEC-1",
        "evidence": "DOC-8",
        "days": "15",
        "calendar": "all",
        "inclusive": "no",
        "channel": "portal",
        "receipt_required": "yes",
        **kwargs,
    }
