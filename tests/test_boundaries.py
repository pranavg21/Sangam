import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from bs4 import BeautifulSoup
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connections, transaction
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader

from desk.models import (
    Allocation,
    Audit,
    Authenticator,
    AuthLog,
    Enrollment,
    Issue,
    Membership,
    Receipt,
    Run,
)
from desk.services import approval, ledger
from desk.services.base import Conflict, Invalid, workspace
from desk.services.intake import make_preview, sign_preview

from .conftest import advice, cover, credit, document, match, signed_in, using_app


def post(m, **kw):
    return {"operation": uuid.uuid4(), "acting_as": m.id, **kw}


def test_scope_missing_wrong_and_reused_after_error(desk, desk2):
    a, b = desk, desk2
    with workspace(a.site):
        run = advice(a)
        assert Run.objects.get().pk == run.pk
    assert not Run.objects.exists()
    with pytest.raises(PermissionDenied), workspace(b.site), workspace(a.site):
        pass
    with workspace(b.site):
        assert not Run.objects.exists()
        run_b = advice(b)
        assert Run.objects.get().pk == run_b.pk
        with pytest.raises(DatabaseError), transaction.atomic():
            Issue.objects.filter(site=b.site).update(owner=a.lead)
    assert not Run.objects.exists()
    with pytest.raises(Invalid), workspace(a.site):
        assert Run.objects.get().pk == run.pk
        raise Invalid("Roll back")
    with workspace(b.site):
        assert Run.objects.get().pk == run_b.pk
    assert not Audit.objects.exists()
    with pytest.raises(DatabaseError), transaction.atomic():
        Audit.objects.create(
            site=a.site, kind="bad", subject=a.site.pk, order=100, digest="x", previous="y"
        )


def test_search_exports_and_object_keys_stay_in_hospital(desk, desk2):
    a, b = desk, desk2
    with workspace(a.site):
        advice(a, "5")
    with workspace(b.site):
        target = advice(b, "89")
        other = credit(b, "20", "994")
        task = Issue.objects.first()
    client = signed_in(a.lead)
    for path in [
        reverse("run", args=[target.pk]),
        reverse("credit", args=[other.pk]),
        reverse("exception", args=[task.pk]),
    ]:
        response = client.get(path)
        assert response.status_code == 404 and b"AD-89" not in response.content
    for route in (
        "/search/?q=AD-89",
        "/settlements/",
        "/bank/",
        "/exceptions/",
        "/reports/",
        "/activity/",
    ):
        response = client.get(route)
        assert response.status_code == 200
        html = BeautifulSoup(response.content, "html.parser")
        assert "AD-89" not in html.get_text() and "TX-994" not in html.get_text()
        assert str(target.id).encode() not in response.content
        if route.startswith("/search/"):
            assert html.select_one('main input[name="q"]')["value"] == "AD-89"
            assert "No records found" in html.get_text()
    for export in ("advice", "actions", "cash", "allocations"):
        response = client.post(reverse("export", args=[export]), post(a.lead))
        assert (
            response.status_code == 200
            and b"AD-89" not in response.content
            and b"TX-994" not in response.content
        )
    assert client.post("/accounts/switch/", post(a.lead, member=str(b.lead.pk))).status_code == 403
    assert client.post("/accounts/switch/", post(b.lead, member=str(b.lead.pk))).status_code == 400
    assert client.get("/?payer=" + str(b.payer.pk)).status_code == 404


def test_idempotent_commit_and_replay_collision(desk):
    a = desk
    client = signed_in(a.billing)
    form, rows = document(a)
    with workspace(a.site):
        signed = sign_preview(a.billing, make_preview(a.billing, "advice", form, rows))
    body = post(a.billing, checked="yes", preview=signed)
    endpoint = reverse("confirm")
    first = client.post(endpoint, body)
    assert first.status_code == 302
    again = client.post(endpoint, body)
    assert again.status_code == 302 and first.url == again.url
    assert client.post(endpoint, {**body, "checked": "no"}).status_code == 409
    assert client.post(endpoint, {**body, "operation": uuid.uuid4()}).status_code == 409
    with workspace(a.site):
        assert Run.objects.count() == Receipt.objects.count() == 1
        assert Audit.objects.filter(kind="change.blocked").exists()


def test_atomic_rollback_on_audit_failure(desk, monkeypatch):
    def stop(*args, **kwargs):
        raise RuntimeError("Could not append")

    monkeypatch.setattr(ledger, "audit", stop)
    with pytest.raises(RuntimeError, match="append"), workspace(desk.site, write=True):
        advice(desk)
    with workspace(desk.site):
        assert (
            not Run.objects.exists() and not Issue.objects.exists() and not Audit.objects.exists()
        )


def test_competing_allocations_have_one_winner(desk):
    d = desk
    with workspace(d.site, write=True):
        a = advice(d)
        b = advice(d, "2")
        lines = [a.lines.get().pk, b.lines.get().pk]
        c = credit(d)
    barrier = Barrier(2)

    def attempt(line):
        try:
            with using_app():
                barrier.wait(timeout=10)
                with workspace(d.site, write=True):
                    ledger.allocate(d.accounts, c.id, line, 2_700_000, "PROOF-6", 1, 1)
                    return "committed"
        except Conflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        states = list(pool.map(attempt, lines))
    assert sorted(states) == ["committed", "conflict"]
    with workspace(d.site):
        assert ledger.remaining(c) == 0
        assert Allocation.objects.count() == 1


def test_stale_close_before_and_after_submission(desk):
    d = desk
    with workspace(d.site):
        run = advice(d)
        cover(d)
        issue = Issue.objects.get(kind="allowance")
    c = signed_in(d.billing)
    view = c.get(reverse("close", args=[run.pk]))
    form = BeautifulSoup(view.content, "html.parser").select_one('form[action$="/submit/"]')
    data = {i["name"]: i["value"] for i in form.select("input")}
    with workspace(d.site):
        Issue.objects.filter(pk=issue.pk).update(version=2)
    assert c.post(form["action"], data).status_code == 409
    with workspace(d.site):
        req = approval.propose_close(d.billing, run, {"version": 1, "verified": "yes"})
        Issue.objects.filter(pk=issue.pk).update(version=3)
        approval.decide(d.lead, req, "approve")
        assert req.state == "stale"


def test_handoff_auth_and_pdf(desk):
    d = desk
    with workspace(d.site):
        run = advice(d)
        c = credit(d)
        match(d, c, run.lines.get(), 2700000)
        cover(d)
        run.refresh_from_db()
        change = approval.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
        approval.decide(d.lead, change, "approve")
        key = change.close.pk
    lead = signed_in(d.lead)
    path = reverse("close-copy", args=[key])
    report = lead.post(path, post(d.lead))
    assert report.status_code == 200
    text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(report.content)).pages)
    assert "AD-1" in text and "27,000" in text and "PROOF-2" in text
    assert "Accounts A" in text and "Lead A" in text and "TX-1" in text
    assert "allowance difference" in text.lower()
    assert signed_in(d.read).post(path, post(d.read)).status_code == 403
    assert signed_in(d.billing).post("/reports/export/cash/", post(d.billing)).status_code == 403
    session = lead.session
    session["verified"] = 0
    session.save()
    assert lead.post(path, post(d.lead)).url == reverse("reauth")
    with workspace(d.site):
        assert Audit.objects.filter(kind="export.close").count() == 1


def test_csrf_and_session_invalidation(desk):
    d = desk
    c = signed_in(d.lead, csrf=True)
    resp = c.get("/")
    assert resp.status_code == 200 and b"Site A" in resp.content
    assert c.post("/accounts/logout/").status_code == 403
    assert "no-store" in resp.headers["Cache-Control"]
    assert "frame-ancestors 'none'" in resp.headers["Content-Security-Policy"]
    d.lead.version += 1
    d.lead.save(update_fields=["version"])
    assert c.get("/").url == reverse("login")


def test_web_role_cannot_own_or_read_global_business(desk, settings):
    from desk.services.base import initial_check

    settings.RUNTIME_ROLE = settings.TEST_ROLE
    initial_check()
    settings.RUNTIME_ROLE = "unexpected_role"
    with pytest.raises(PermissionDenied):
        initial_check()
    with workspace(desk.site):
        advice(desk)
        with pytest.raises(DatabaseError), transaction.atomic():
            Run.objects.all().update(net_control=0)


def test_role_change_hands_off_and_invalidates(desk):
    d = desk
    old = signed_in(d.billing)
    with workspace(d.site):
        advice(d)
        task = Issue.objects.get(kind="allowance")
        assert task.owner_id == d.billing.pk
        request = approval.propose_change(
            d.lead, "access", d.billing, {"version": 1, "role": "inactive", "evidence": "ADM-1"}
        )
        with pytest.raises(Invalid):
            approval.decide(d.lead, request, "approve")
        approval.decide(d.deputy, request, "approve")
        task.refresh_from_db()
        assert d.billing.id not in (task.owner_id, task.deputy_id)
    assert old.get("/").url == reverse("login")


def test_denied_maker_is_recorded(desk):
    d = desk
    with workspace(d.site):
        r = advice(d)
        cover(d)
        item = approval.propose_close(d.lead, r, {"version": 1, "verified": "yes"})
    c = signed_in(d.lead)
    path = reverse("decide", args=[item.id])
    assert c.post(path, post(d.lead, checked="yes", decision="approve")).status_code == 422
    with workspace(d.site):
        assert Audit.objects.filter(kind="change.blocked", actor=d.lead).exists()
        item.refresh_from_db()
        assert item.state == "pending"


def test_auth_throttle_scoped_by_ip_and_cross_site_reauth(sites, settings, monkeypatch):
    d, desk2 = sites
    d.lead.user.set_password("x" * 20)
    d.lead.user.save(update_fields=["password"])
    anon = signed_in(d.lead)
    anon.post("/accounts/logout/", post(d.lead))
    settings.SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    for attempt in range(6):
        resp = anon.post(
            "/accounts/login/",
            {"username": d.lead.user.username, "password": "wrong"},
            REMOTE_ADDR="203.0.113.10",
            HTTP_X_FORWARDED_FOR=f"198.51.100.{attempt}, 203.0.113.10",
        )
        assert resp.status_code == 401
    blocked = anon.post(
        "/accounts/login/",
        {"username": d.lead.user.username, "password": "wrong"},
        REMOTE_ADDR="203.0.113.10",
        HTTP_X_FORWARDED_FOR="198.51.100.99, 203.0.113.10",
    )
    assert blocked.status_code == 429
    other_ip = anon.post(
        "/accounts/login/",
        {"username": d.lead.user.username, "password": "wrong"},
        REMOTE_ADDR="198.51.100.20",
        HTTP_X_FORWARDED_FOR="198.51.100.20",
    )
    assert other_ip.status_code == 401
    Enrollment.objects.create(
        user=d.billing.user,
        token_hash="z" * 64,
        expires=timezone.now() + timedelta(days=1),
    )
    for _ in range(6):
        assert (
            anon.post(
                "/accounts/enroll/",
                {"username": d.billing.user.username, "invite": "bad", "password": "x" * 20},
                REMOTE_ADDR="203.0.113.55",
            ).status_code
            == 422
        )
    assert (
        anon.post(
            "/accounts/enroll/",
            {"username": d.billing.user.username, "invite": "bad", "password": "x" * 20},
            REMOTE_ADDR="203.0.113.55",
        ).status_code
        == 429
    )
    assert (
        anon.post(
            "/accounts/enroll/",
            {"username": d.billing.user.username, "invite": "bad", "password": "x" * 20},
            REMOTE_ADDR="198.51.100.55",
        ).status_code
        == 422
    )
    second_ms = Membership.objects.create(site=desk2.site, user=d.lead.user, role="finance")
    Authenticator.objects.create(
        user=d.lead.user, credential_id=b"test-cred-1", public_key=b"test-pk-1", label="Primary"
    )
    c = signed_in(d.lead)
    session = c.session
    session["verified"] = 0
    session.save()
    assert c.get("/accounts/reauth/?back=/reports/").status_code == 200
    assert c.post("/accounts/switch/", post(d.lead, member=str(second_ms.pk))).status_code == 302
    import webauthn

    monkeypatch.setattr(
        webauthn,
        "verify_authentication_response",
        lambda **kwargs: pytest.fail("Should reject membership mismatch before WebAuthn"),
    )
    res = c.post("/accounts/verify/", {"credential": '{"id":"dGVzdC1jcmVkLTE"}'})
    assert res.status_code == 403
    assert c.session["verified"] == 0 and AuthLog.objects.filter(event="key.failed").exists()

    def db_down(*args, **kwargs):
        raise DatabaseError("connection refused")

    from desk.models import Throttle

    monkeypatch.setattr(Throttle.objects, "filter", db_down)
    outage = anon.post("/accounts/login/", {"username": d.lead.user.username, "password": "wrong"})
    assert outage.status_code == 503 and b"continuity sheet" in outage.content
