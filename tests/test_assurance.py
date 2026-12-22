import json
import time
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.utils import timezone
from freezegun import freeze_time

from desk.management.commands.check_integrity import check_site
from desk.models import Audit, AuthLog, Enrollment, Issue, Membership, Run, Site, Throttle
from desk.services import approval
from desk.services.assurance import verify
from desk.services.base import Invalid, ensure_writer, workspace
from desk.views.auth import protect

from .conftest import advice, cover, credit, match, signed_in, using_app, using_ops


def test_tamper_detection_freezes_site(sites):
    d, b = sites
    with using_app(), workspace(d.site):
        run = advice(d)
        entry = credit(d)
        match(d, entry, run.lines.get(), 2700000)
        cover(d)
        run.refresh_from_db()
        req = approval.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
        approval.decide(d.lead, req, "approve")
        assert not verify(d.site)["errors"]
    with workspace(d.site):
        Run.objects.filter(pk=run.pk).update(gross_control=1)
        Audit.objects.filter(order=1, site=d.site).update(summary="Changed")
    report = check_site(d.site)
    assert report["errors"]["source_control"] == report["errors"]["audit_chain"] == 1
    d.site.refresh_from_db()
    b.site.refresh_from_db()
    assert d.site.frozen and not b.site.frozen
    with using_app(), workspace(d.site), pytest.raises(Invalid, match="paused"):
        ensure_writer(d.billing)
    with pytest.raises(CommandError, match="integrity"):
        call_command(
            "custody", "unfreeze", site=str(d.site.id), proof="AUTH-1", counterproof="AUTH-2"
        )


def test_custody_invite_recovery_retirement_and_holds(transactional_db, tmp_path):
    def do(action, **kwargs):
        out = StringIO()
        call_command("custody", action, proof="AUTH-1", counterproof="AUTH-2", stdout=out, **kwargs)
        return out.getvalue().strip()

    key = do("site", organisation="Test Group", name="Test Clinic", city="Pune", account="INR-01")
    site = Site.objects.get(pk=key)
    do("payer", site=key, payer="PRM", name="Prism Test")
    path = tmp_path / "key"
    do(
        "invite",
        site=key,
        username="staff.test",
        first="Test",
        last="Reviewer",
        role="finance",
        out=str(path),
    )
    assert len(path.read_text().strip()) >= 42 and path.stat().st_mode & 0o077 == 0
    entry = Enrollment.objects.get()
    assert path.read_text().strip() != entry.token_hash
    member = Membership.objects.get(site=site)
    logged = signed_in(member)
    assert logged.get("/").status_code == 200
    do("suspend", site=key, username="staff.test")
    assert logged.get("/").status_code == 302 and not Enrollment.objects.exists()
    do("recover", site=key, username="staff.test", out=str(tmp_path / "replace"))
    assert Enrollment.objects.exists()
    do("hold", site=key)
    do("retire", site=key, through=timezone.localdate().isoformat())
    out = tmp_path / "export.json"
    assert "SHA-256" in do("export", site=key, out=str(out))
    payload = json.loads(out.read_text())
    assert payload["site"]["id"] == key and "password" not in out.read_text()
    with freeze_time(timezone.now() + timezone.timedelta(days=1)):
        with pytest.raises(CommandError, match="hold"):
            do("erase", site=key, confirm=key)
        do("release", site=key)
        with pytest.raises(CommandError, match="exact"):
            do("erase", site=key, confirm=str(uuid4()))
        do("erase", site=key, confirm=key)
    assert not Site.objects.exists() and not Enrollment.objects.exists()


def test_custody_delivery_survives_output_failure_and_rolls_back_cleanly(
    sites, tmp_path, monkeypatch
):
    import hashlib

    from django.db import transaction

    from desk.management.commands import custody

    d = sites[0]
    path = tmp_path / "complete.json"

    def export(output):
        call_command(
            "custody",
            "export",
            site=str(d.site.pk),
            proof="OK-1",
            counterproof="OK-2",
            out=str(path),
            stdout=output,
        )

    with pytest.raises(RuntimeError), transaction.atomic():
        export(StringIO())
        assert not path.exists()
        raise RuntimeError("Exercise rollback before publication")
    with workspace(d.site):
        assert not Audit.objects.filter(kind="custody.export").exists()

    def fail_link(*args):
        raise OSError("No space for the final directory entry")

    with monkeypatch.context() as m:
        m.setattr(custody.os, "link", fail_link)
        with pytest.raises(CommandError, match="could not be confirmed"):
            export(StringIO())
    assert not path.exists() and not list(tmp_path.glob(".sangam-*"))
    with workspace(d.site):
        failed = Audit.objects.get(kind="custody.delivery_incomplete")
        assert Audit.objects.get(kind="custody.export").data["delivery"] == failed.data["delivery"]

    class BrokenOutput(StringIO):
        def write(self, value):
            raise BrokenPipeError

    with pytest.raises(BrokenPipeError):
        export(BrokenOutput())
    data = path.read_bytes()
    receipt = json.loads(data)["delivery"]
    with workspace(d.site):
        assert Audit.objects.filter(kind="custody.export", data__delivery=receipt).exists()
        delivered = Audit.objects.get(kind="custody.delivered", data__delivery=receipt)
        assert delivered.data["sha256"] == hashlib.sha256(data).hexdigest()
    with pytest.raises(CommandError, match="new absolute"):
        export(StringIO())
    assert path.read_bytes() == data


def test_no_demo_or_admin_backdoor(sites):
    with pytest.raises(CommandError, match="demo"):
        call_command("seed_demo")
    with using_app(), pytest.raises(CommandError, match="separately"):
        from django.conf import settings
        from django.test.utils import override_settings

        with override_settings(RUNTIME_ROLE=settings.TEST_ROLE):
            call_command(
                "custody", "hold", site=str(sites[0].site.id), proof="AUTH-1", counterproof="AUTH-2"
            )


def test_reversal_reopens_a_paid_allowance(current):
    from .conftest import row

    d = current
    base = advice(d)
    item = Issue.objects.get(line__run=base, kind="allowance")
    supplement = advice(
        d,
        "2",
        rows=[
            row(
                "2", claim="CL-1", kind="supplement", expected="", gross="2000", tax="0", net="2000"
            )
        ],
    )
    movement = match(d, credit(d, "2000"), supplement.lines.get(), 200000)
    item.refresh_from_db()
    change = approval.propose_change(
        d.billing,
        "resolve",
        item,
        {"version": item.version, "outcome": "paid", "evidence": "REF-1"},
    )
    approval.decide(d.lead, change, "approve")
    reversal = approval.propose_change(d.accounts, "reversal", movement, {"evidence": "REF-2"})
    approval.decide(d.deputy, reversal, "approve")
    item.refresh_from_db()
    assert item.state == "review" and not item.outcome
    assert not verify(d.site)["errors"]


def test_emergency_suspension_reassigns_cases_and_invalidates_requests(sites):

    d = sites[0]
    d.billing.user.username = "billing.named"
    d.billing.user.save(update_fields=["username"])
    with workspace(d.site, write=True):
        run = advice(d)
        issue = Issue.objects.get(kind="allowance")
        original_deputy = issue.deputy_id
        cover(d)
        req = approval.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    call_command(
        "custody",
        "suspend",
        site=str(d.site.pk),
        username="billing.named",
        proof="ORI-1",
        counterproof="ORI-2",
    )
    with workspace(d.site):
        req.refresh_from_db()
        issue.refresh_from_db()
        run.refresh_from_db()
        assert req.state == "stale" and run.status == "review"
        assert issue.owner_id == original_deputy
        assert issue.owner_id != issue.deputy_id and issue.deputy_id != d.billing.pk
        assert verify(d.site)["errors"] == {}


def test_emergency_suspension_waits_for_a_concurrent_save(sites):
    d = sites[0]
    d.billing.user.username = "billing.named"
    d.billing.user.save(update_fields=["username"])

    def suspend():
        try:
            call_command(
                "custody",
                "suspend",
                site=str(d.site.pk),
                username="billing.named",
                proof="ORI-1",
                counterproof="ORI-2",
            )
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with workspace(d.site, write=True):
            task = pool.submit(suspend)
            deadline = time.monotonic() + 2
            waiting = False
            while not waiting and not task.done() and time.monotonic() < deadline:
                with connection.cursor() as c:
                    c.execute(
                        "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted"
                        " AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))"
                    )
                    waiting = c.fetchone()[0]
                time.sleep(0.02)
            assert waiting
            advice(d)
        task.result(timeout=10)
    d.billing.user.refresh_from_db()
    assert not d.billing.user.is_active
    with workspace(d.site):
        assert Run.objects.count() == 1 and verify(d.site)["errors"] == {}


def test_understaffed_emergency_freezes_until_handoff(sites):

    d = sites[0]
    d.billing.user.username = "billing.named"
    d.billing.user.save(update_fields=["username"])
    with workspace(d.site, write=True):
        advice(d)
        Membership.objects.filter(site=d.site).exclude(pk__in=(d.billing.id, d.accounts.id)).update(
            active=False
        )
    kwargs = dict(site=str(d.site.id), proof="REF-1", counterproof="REF-2")
    call_command("custody", "suspend", username="billing.named", **kwargs)
    d.site.refresh_from_db()
    d.billing.user.refresh_from_db()
    assert d.site.frozen and not d.billing.user.is_active
    Membership.objects.filter(site=d.site).update(active=True)
    call_command("custody", "handoff", username="billing.named", **kwargs)
    call_command("custody", "unfreeze", **kwargs)
    d.site.refresh_from_db()
    assert not d.site.frozen


def test_check_integrity_under_ops_role_and_housekeeping(sites, monkeypatch):
    from datetime import timedelta

    import boto3
    from django.contrib.sessions.models import Session

    d = sites[0]
    with using_app(), workspace(d.site, write=True):
        advice(d)
    now = timezone.now()
    Session.objects.create(
        session_key="expired-session", session_data="{}", expire_date=now - timedelta(minutes=5)
    )
    Enrollment.objects.create(
        user=d.lead.user, token_hash="h" * 64, expires=now - timedelta(minutes=5)
    )
    Throttle.objects.create(key="k" * 64, start=now - timedelta(hours=2), count=3)
    old_log = AuthLog.objects.create(principal="p" * 64, event="sign-in.failed")
    AuthLog.objects.filter(pk=old_log.pk).update(created=now - timedelta(days=400))
    fresh_log = AuthLog.objects.create(principal="q" * 64, event="sign-in.verified")
    uploads = []

    class FakeS3:
        def put_object(self, **kwargs):
            uploads.append(kwargs)

    monkeypatch.setattr(boto3, "client", lambda *a, **kw: FakeS3())
    monkeypatch.setenv("SANGAM_EVIDENCE_BUCKET", "ev-bucket")
    monkeypatch.setenv("SANGAM_EVIDENCE_KEY", "ev-key")
    monkeypatch.setenv("SANGAM_EVIDENCE_ACCOUNT", "123456789012")
    monkeypatch.setenv("SANGAM_LOCK_DAYS", "30")
    with using_ops():
        report = check_site(d.site, publish=True)
        assert not report["errors"]
        call_command("check_integrity", housekeeping=True)
    d.site.refresh_from_db()
    assert d.site.last_integrity is not None and d.site.last_digest is not None
    assert not d.site.frozen
    assert len(uploads) == 1 and uploads[0]["ObjectLockMode"] == "COMPLIANCE"
    assert uploads[0]["ExpectedBucketOwner"] == "123456789012"
    assert uploads[0]["ChecksumAlgorithm"] == "SHA256"
    assert not Session.objects.filter(pk="expired-session").exists()
    assert not Enrollment.objects.exists() and not Throttle.objects.exists()
    assert list(AuthLog.objects.values_list("pk", flat=True)) == [fresh_log.pk]


def test_multi_site_custody_assign_suspend_recover_and_erase(transactional_db, tmp_path):
    def do(action, **kwargs):
        out = StringIO()
        call_command("custody", action, proof="AUTH-1", counterproof="AUTH-2", stdout=out, **kwargs)
        return out.getvalue().strip()

    key_a = do("site", organisation="Org Alpha", name="Hospital A", city="Pune", account="AC-1")
    key_b = do("site", organisation="Org Beta", name="Hospital B", city="Pune", account="AC-2")
    site_a, site_b = Site.objects.get(pk=key_a), Site.objects.get(pk=key_b)
    do("payer", site=key_a, payer="PAYA", name="Payer A")
    do("payer", site=key_b, payer="PAYB", name="Payer B")
    do(
        "invite",
        site=key_a,
        username="multi.staff",
        first="Multi",
        last="Staff",
        role="billing",
        out=str(tmp_path / "inv-a"),
    )
    with pytest.raises(CommandError, match="assign"):
        do(
            "invite",
            site=key_b,
            username="multi.staff",
            first="Multi",
            last="Staff",
            role="finance",
            out=str(tmp_path / "dup"),
        )
    do("assign", site=key_b, username="multi.staff", role="finance")
    assert Membership.objects.filter(user__username="multi.staff").count() == 2
    assert Enrollment.objects.filter(user__username="multi.staff").count() == 1
    do(
        "invite",
        site=key_a,
        username="lead.one",
        first="Lead",
        last="One",
        role="finance",
        out=str(tmp_path / "lead-a"),
    )
    do(
        "invite",
        site=key_a,
        username="acct.one",
        first="Acct",
        last="One",
        role="accounts",
        out=str(tmp_path / "acct-a"),
    )
    ms_a = Membership.objects.get(site=site_a, user__username="multi.staff")
    ms_b = Membership.objects.get(site=site_b, user__username="multi.staff")
    from desk.services import intake, ledger

    today = timezone.localdate().isoformat()
    row_data = {
        "line": "L-1",
        "claim": "C-1",
        "kind": "initial",
        "expected": "1000",
        "basis": "contract",
        "evidence": "DOC-1",
        "gross": "900",
        "tax": "0",
        "adjustment": "0",
        "adjustment_type": "none",
        "prior_run": "",
        "prior_line": "",
        "net": "900",
        "reason": "short",
    }
    do("assign", site=key_b, username="lead.one", role="finance")
    for s, actor, ref in ((site_a, ms_a, "ADV-A1"), (site_b, ms_b, "ADV-B1")):
        with workspace(s, write=True):
            p = s.payer_set.get()
            fields = {
                "ref": ref,
                "payer": p.pk,
                "decision": today,
                "received": today,
                "source": "SRC-1",
                "count": "1",
                "gross": "900",
                "net": "900",
            }
            ledger.post(actor, intake.make_preview(actor, "advice", fields, [row_data]))
    AuthLog.objects.create(principal=str(ms_b.pk), event="workspace.changed")
    AuthLog.objects.create(principal=protect("multi.staff"), event="signed-out")
    do("suspend", site=key_a, username="multi.staff")
    ms_a.refresh_from_db()
    ms_b.refresh_from_db()
    site_a.refresh_from_db()
    site_b.refresh_from_db()
    assert not ms_b.user.is_active and ms_a.version == 2 and ms_b.version == 2
    assert not site_a.frozen and site_b.frozen
    do("assign", site=key_b, username="acct.one", role="accounts")
    do("handoff", site=key_b, username="multi.staff")
    do("unfreeze", site=key_b)
    do("recover", site=key_b, username="multi.staff", out=str(tmp_path / "rec"))
    site_b.refresh_from_db()
    assert not site_b.frozen and Enrollment.objects.filter(user=ms_b.user).count() == 1
    from django.db import transaction

    with transaction.atomic():
        with workspace(site_a):
            pass
        with workspace(site_b):
            pass
    for target_site in (site_a, site_b):
        with workspace(target_site):
            assert verify(target_site)["errors"] == {}
    do("retire", site=key_b, through=today)
    with freeze_time(timezone.now() + timezone.timedelta(days=1)):
        do("erase", site=key_b, confirm=key_b)
    assert not Site.objects.filter(pk=key_b).exists() and Site.objects.filter(pk=key_a).exists()
    assert not AuthLog.objects.filter(principal=str(ms_b.pk)).exists()
    assert AuthLog.objects.filter(principal=protect("multi.staff")).exists()


def test_custody_site_reuses_existing_organisation(transactional_db):
    from io import StringIO

    from django.core.management import call_command

    from desk.models import Organisation, Site

    buf = StringIO()
    call_command(
        "custody",
        "site",
        organisation="Group Hospitals",
        name="Hospital One",
        city="Pune",
        account="AC-10",
        proof="PR-1",
        counterproof="PR-2",
        stdout=buf,
    )
    first_id = buf.getvalue().strip()
    org = Site.objects.get(pk=first_id).organisation
    buf2 = StringIO()
    call_command(
        "custody",
        "site",
        org=str(org.pk),
        name="Hospital Two",
        city="Pimpri",
        account="AC-20",
        proof="PR-3",
        counterproof="PR-4",
        stdout=buf2,
    )
    second = Site.objects.get(pk=buf2.getvalue().strip())
    assert second.organisation_id == org.pk
    assert Organisation.objects.filter(name="Group Hospitals").count() == 1
