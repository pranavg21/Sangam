"""Verify handoff files independently of the report views."""

import csv
import hashlib
import io
import json
import zipfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connections
from django.utils import timezone

from desk.models import Audit, Credit, Issue, Membership
from desk.services import approval, ledger
from desk.services.base import workspace
from desk.views import reports

from .conftest import advice, credit, match, row, signed_in, using_app


def download(d, kind):
    return signed_in(d.lead).post(
        f"/reports/export/{kind}/", dict(period="30", acting_as=d.lead.pk, operation=uuid4())
    )


def records(response):
    assert response.status_code == 200
    return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))


def test_large_continuity_copy_parts_are_complete_during_a_concurrent_write(desk, monkeypatch):
    d = desk
    today = timezone.localdate()
    with workspace(d.site, write=True):
        credits = Credit.objects.bulk_create(
            [
                Credit(
                    site=d.site,
                    payer=d.payer,
                    token=f"TX-{i}",
                    posted=today,
                    value_date=today,
                    amount=100,
                    source="BATCH-1",
                    entered_by=d.accounts,
                )
                for i in range(1, 10002)
            ],
            batch_size=500,
        )
        work = Issue.objects.bulk_create(
            [
                Issue(
                    site=d.site,
                    kind="unapplied",
                    amount=100,
                    credit=c,
                    owner=d.accounts,
                    deputy=d.boss,
                    next_date=today,
                    action="allocate",
                )
                for c in credits
            ],
            batch_size=500,
        )
        expected = {str(i.pk) for i in work}
        signature = reports.worklist_summary(d.site)[0]
    original = reports.action_rows

    def insert():
        try:
            with using_app(), workspace(d.site, write=True):
                credit(d, "5", "11000")
        finally:
            connections.close_all()

    def change_after_count(site):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(insert).result(timeout=8)
        yield from original(site)

    monkeypatch.setattr(reports, "action_rows", change_after_count)
    response = download(d, "actions")
    assert response.status_code == 200 and response["Content-Type"] == "application/zip"
    seen = []
    with zipfile.ZipFile(io.BytesIO(b"".join(response.streaming_content))) as bundle:
        assert bundle.testzip() is None
        metadata = json.loads(bundle.read("manifest.json"))
        assert metadata["rows"] == 10001
        assert metadata["handoff"] == signature
        assert metadata["export_id"] == response["X-Export-ID"]
        assert [p["rows"] for p in metadata["parts"]] == [10000, 1]
        for part in metadata["parts"]:
            body = bundle.read(part["file"])
            assert hashlib.sha256(body).hexdigest() == part["sha256"]
            data = list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
            assert len(data) == part["rows"]
            for item in data:
                assert item["export_id"] == metadata["export_id"]
                assert item["site_id"] == str(d.site.pk) and item["payer_code"] == d.payer.code
                seen.append(item["issue_id"])
    assert len(seen) == len(set(seen)) == 10001 and set(seen) == expected
    with workspace(d.site):
        assert Issue.objects.count() == 10002
        entry = Audit.objects.get(kind="export.actions")
        assert entry.data["count"] == 10001 and entry.data["digest"] == signature
        assert entry.data["export_id"] == metadata["export_id"]
        assert reports.worklist_summary(d.site)[0] != signature


def test_changed_access_during_export_prevents_release(sites, monkeypatch):
    d = sites[0]
    with workspace(d.site, write=True):
        advice(d)
    original = reports.action_rows

    def revoke():
        try:
            with workspace(d.site, write=True):
                Membership.objects.filter(pk=d.lead.pk).update(active=False)
        finally:
            connections.close_all()

    def change_after_count(site):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(revoke).result(timeout=8)
        yield from original(site)

    monkeypatch.setattr(reports, "action_rows", change_after_count)
    with using_app():
        response = download(d, "actions")
        assert response.status_code == 403 and "Content-Disposition" not in response
        with workspace(d.site):
            assert not Audit.objects.filter(kind="export.actions").exists()


def test_voided_sources_keep_the_complete_allocation_history(desk):
    d = desk
    with workspace(d.site, write=True):
        run = advice(d)
        bank = credit(d)
        match(d, bank, run.lines.get(), 2700000)
        movement = bank.allocations.get()
        ledger.reverse(d.lead, movement, "REV-1")
        for action, source in (("cancel", run), ("void", bank)):
            source.refresh_from_db()
            req = approval.propose_change(
                d.accounts, action, source, dict(version=source.version, evidence="VD-1")
            )
            approval.decide(d.boss, req, "approve")
    data = records(download(d, "allocations"))
    assert len(data) == 2
    assert {r["reverses"] for r in data} == {"", str(movement.pk)}
    assert sum(Decimal(r["allocated_inr"]) for r in data) == 0
    assert all(r["advice_status"] == r["credit_status"] == "void" for r in data)
    assert all(r["payer_code"] == d.payer.code and r["site_id"] == str(d.site.pk) for r in data)
    assert records(download(d, "cash")) == records(download(d, "advice")) == []


def test_equal_display_names_and_equal_claims_do_not_collapse_in_exports(sites):
    d = sites[0]
    with workspace(d.site, write=True):
        d.second.name = d.payer.name
        d.second.save(update_fields=["name"])
        for payer in (d.payer, d.second):
            advice(
                d, age=2, payer=payer, rows=[row(expected="200", gross="100", net="100", tax="0")]
            )
            advice(
                d,
                "2",
                payer=payer,
                rows=[
                    row(
                        "2",
                        claim="CL-1",
                        kind="supplement",
                        expected="",
                        gross="100",
                        tax="0",
                        net="100",
                    )
                ],
            )
    with using_app():
        for kind in ("advice", "actions"):
            data = records(download(d, kind))
            if kind == "actions":
                data = [x for x in data if x["question"] == "Cash outstanding"]
                assert len({x["issue_id"] for x in data}) == 4
            assert len(data) == 4
            assert len({(r["payer_code"], r["advice"], r["line"]) for r in data}) == 4


@pytest.mark.parametrize("kind", ["actions", "cash", "advice", "allocations"])
def test_named_export_rechecks_quota_before_release(desk, kind):
    d = desk
    with workspace(d.site, write=True):
        advice(d)
        for _ in range(20):
            from desk.services.base import audit

            audit(d.lead, "export.cash", d.site, "Previous synthetic export")
    result = download(d, kind)
    assert result.status_code == 400 and b"Hourly export limit" in result.content
    assert "Content-Disposition" not in result
