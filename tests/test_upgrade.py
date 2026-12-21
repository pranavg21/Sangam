"""Exercise the deployed schema boundary and the offline reconciliation workflow."""

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from desk.models import Audit, Issue, Rule
from desk.services import approval, assurance, reviews
from desk.services.base import workspace

from .conftest import advice, date_for, rule_data, using_ops


def reconcile(d, issue, **kwargs):
    call_command(
        "custody",
        "reconcile",
        site=str(d.site.pk),
        issue=str(issue.pk),
        proof="AUTH-1",
        counterproof="AUTH-2",
        **kwargs,
    )


def test_legacy_cutoff_can_be_rechecked_without_automatic_unfreeze(sites):
    d = sites[0]
    with workspace(d.site, write=True):
        req = approval.new_rule(d.billing, rule_data(d))
        approval.decide(d.lead, req, "approve")
        advice(d)
        issue = Issue.objects.get(kind="allowance")
        reviews.verify_deadline(
            d.billing,
            issue,
            dict(
                version=issue.version,
                rule=req.target,
                trigger_date=date_for(),
                trigger_proof="PF-2",
            ),
        )
        Rule.objects.filter(pk=req.target).update(superseded_at=timezone.now())
        d.site.frozen = True
        d.site.save(update_fields=["frozen"])
        assert assurance.verify(d.site)["errors"] == {"deadline_source": 1}
    reconcile(d, issue)
    d.site.refresh_from_db()
    assert d.site.frozen
    with using_ops(), workspace(d.site):
        issue.refresh_from_db()
        assert not issue.due and not issue.rule_id and issue.next_date == timezone.localdate()
        assert Audit.objects.filter(kind="custody.reconciled", data__issue=str(issue.pk)).exists()
        assert assurance.verify(d.site)["errors"] == {}
    with pytest.raises(CommandError, match="No supported"):
        reconcile(d, issue)
    call_command("custody", "unfreeze", site=str(d.site.pk), proof="AUTH-3", counterproof="AUTH-4")
    d.site.refresh_from_db()
    assert not d.site.frozen


def test_query_upgrade_preserves_only_provable_references(sites):
    # This real downgrade/upgrade runs only on the disposable pytest database.
    before = [("desk", "0002_protect_ledger")]
    after = [("desk", "0003_preserve_query_reference")]
    old = MigrationExecutor(connection)
    try:
        # Create the existing financial objects under normal application code first.
        lines = []
        for d in sites:
            with workspace(d.site, write=True):
                lines.append(advice(d).lines.get())
        old.migrate(before)
        LegacyIssue = old.loader.project_state(before).apps.get_model("desk", "Issue")
        for d, line in zip(sites, lines, strict=True):
            with workspace(d.site, write=True):
                for version, evidence in ((1, "OLD-7"), (3, "RSP-8")):
                    LegacyIssue.objects.create(
                        site_id=d.site.pk,
                        kind="query",
                        line_id=line.pk,
                        owner_id=d.billing.pk,
                        deputy_id=d.lead.pk,
                        next_date=timezone.localdate(),
                        version=version,
                        evidence=evidence,
                    )
    finally:
        MigrationExecutor(connection).migrate(after)
    for d in sites:
        with workspace(d.site):
            legacy = Issue.objects.get(site=d.site, kind="query", version=3)
            untouched = Issue.objects.get(site=d.site, kind="query", version=1)
            assert untouched.opening_reference == "OLD-7"
            assert legacy.opening_reference == "" and legacy.evidence == "RSP-8"
        with pytest.raises(CommandError, match="another query"):
            reconcile(d, legacy, reference="OLD-7")
        reconcile(d, legacy, reference="ORIG-8")
        with workspace(d.site):
            legacy.refresh_from_db()
            assert legacy.opening_reference == "ORIG-8" and legacy.evidence == "RSP-8"
            assert assurance.verify(d.site)["errors"] == {}
        with pytest.raises(CommandError, match="Only a legacy"):
            reconcile(d, legacy, reference="ORIG-9")
