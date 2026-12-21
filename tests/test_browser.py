"""Real Chromium, real PostgreSQL, disposable data and a virtual user-verified passkey."""

import os
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest
from django.conf import settings
from django.core.management import call_command
from django.db.backends.signals import connection_created
from playwright.sync_api import expect, sync_playwright
from psycopg import sql

from desk.models import Authenticator, Enrollment
from desk.services.base import workspace

from .conftest import advice, cover, credit, match, mk_site, signed_in

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@contextmanager
def chromium():
    path = os.environ.get("CHROMIUM_PATH") or shutil.which("chromium")
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True, executable_path=path, args=["--disable-dev-shm-usage"])
        yield b
        b.close()


@pytest.fixture
def ready_server(live_server, settings):
    import threading
    from urllib.parse import urlsplit

    main = threading.get_ident()

    def restrict(sender, connection, **kwargs):
        if threading.get_ident() != main:
            with connection.cursor() as cur:
                cur.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(settings.TEST_ROLE)))

    connection_created.connect(restrict, weak=False)
    url = live_server.url
    settings.ORIGIN = url
    settings.RP_ID = urlsplit(url).hostname
    settings.CSRF_TRUSTED_ORIGINS = [url]
    settings.ALLOWED_HOSTS = [settings.RP_ID, "testserver"]
    settings.WHITENOISE_AUTOREFRESH = True
    settings.WHITENOISE_USE_FINDERS = True
    try:
        yield url
    finally:
        connection_created.disconnect(restrict)


def as_member(browser, url, cookie):
    ctx = browser.new_context(locale="en-IN")
    ctx.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": url}])
    p = ctx.new_page()
    p.set_default_timeout(6000)
    return p


def test_enrol_and_sign_in(ready_server, tmp_path):
    d = mk_site("C")
    target = tmp_path / "invite"
    name = "test.operator"
    call_command(
        "custody",
        "invite",
        proof="APP-100",
        counterproof="APP-101",
        site=str(d.site.id),
        username=name,
        first="Authorised",
        last="User",
        role="finance",
        out=str(target),
    )
    token = target.read_text().strip()
    secret = "Peacock ginger lamp " + os.urandom(15).hex()
    with chromium() as browser:
        ctx = browser.new_context(locale="en-IN")
        p = ctx.new_page()
        p.set_default_timeout(7500)
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        auth = ctx.new_cdp_session(p)
        auth.send("WebAuthn.enable")
        auth.send(
            "WebAuthn.addVirtualAuthenticator",
            {
                "options": {
                    "protocol": "ctap2",
                    "transport": "internal",
                    "hasResidentKey": True,
                    "hasUserVerification": True,
                    "isUserVerified": True,
                    "automaticPresenceSimulation": True,
                }
            },
        )
        p.goto(ready_server + "/accounts/enroll/")
        p.locator('input[name="username"]').fill(name)
        p.locator('input[name="invite"]').fill(token)
        p.locator('input[name="password"]').fill(secret)
        p.get_by_role("button", name="Set up passkey").click()
        p.get_by_role("button", name="Register passkey").click()
        expect(p.locator("h1")).to_have_text("Overview")
        p.locator(".profile summary").click()
        p.get_by_role("button", name="Sign out").click()
        expect(p.locator("h1")).to_have_text("Sign in")
        p.get_by_label("Username").fill(name)
        p.get_by_label("Password").fill(secret)
        p.get_by_role("button", name="Continue").click()
        p.get_by_role("button", name="Use passkey").click()
        expect(p.locator("h1")).to_have_text("Overview")
        p.goto(ready_server + "/accounts/reauth/?back=/reports/")
        p.get_by_role("button", name="Use passkey").click()
        expect(p.locator("h1")).to_have_text("Reports")
        assert not errors
        ctx.close()
    assert not Enrollment.objects.exists()
    assert Authenticator.objects.filter(user__username=name).count() == 1


def tab_to(page, target):
    """Follow natural focus order. Do not move focus or scroll a target into view for the user."""
    expect(target).to_be_visible()
    for _ in range(70):
        page.keyboard.press("Tab")
        if target.evaluate("node => document.activeElement === node"):
            assert target.evaluate(
                """node => {
                  const s = getComputedStyle(node), r = node.getBoundingClientRect();
                  const center = document.elementFromPoint(r.x + r.width/2, r.y + r.height/2);
                  return node.matches(':focus-visible') && s.outlineStyle !== 'none'
                    && parseFloat(s.outlineWidth) >= 2 && center && node.contains(center);
                }"""
            ), f"Focus indicator missing or obscured on {target}"
            return
    pytest.fail(f"Could not tab to {target}")


@pytest.mark.parametrize("width, height", [(1280, 900), (640, 450)])
def test_two_people_close_and_download(ready_server, width, height):
    d = mk_site("D")
    with workspace(d.site):
        run = advice(d)
        entry = credit(d)
        match(d, entry, run.lines.get(), 2700000)
        cover(d)
    billing = signed_in(d.billing).cookies[settings.SESSION_COOKIE_NAME].value
    finance = signed_in(d.lead).cookies[settings.SESSION_COOKIE_NAME].value
    with chromium() as browser:
        maker = as_member(browser, ready_server, billing)
        maker.set_viewport_size({"width": width, "height": height})
        maker.goto(ready_server + "/settlements/")
        tab_to(maker, maker.get_by_role("link", name="AD-1", exact=True))
        maker.keyboard.press("Enter")
        tab_to(maker, maker.get_by_role("link", name="Review close"))
        maker.keyboard.press("Enter")
        tab_to(maker, maker.locator('input[name="verified"]'))
        maker.keyboard.press("Space")
        tab_to(maker, maker.get_by_role("button", name="Submit for approval"))
        maker.keyboard.press("Enter")
        expect(maker.locator("h1")).to_have_text("Settlement close")
        expect(maker.locator('button[value="approve"]')).to_have_count(0)
        reviewer = as_member(browser, ready_server, finance)
        reviewer.set_viewport_size({"width": width, "height": height})
        reviewer.goto(maker.url)
        tab_to(reviewer, reviewer.locator('input[name="checked"]'))
        reviewer.keyboard.press("Space")
        tab_to(reviewer, reviewer.locator('button[value="approve"]'))
        reviewer.keyboard.press("Enter")
        expect(reviewer.locator(".notice.good")).to_contain_text("Approved")
        tab_to(reviewer, reviewer.get_by_role("button", name="PDF"))
        with reviewer.expect_download() as pdf:
            reviewer.keyboard.press("Enter")
        assert Path(pdf.value.path()).read_bytes().startswith(b"%PDF")
    with workspace(d.site):
        run.refresh_from_db()
        assert run.status == "exceptions"


def test_manual_entry_to_match(ready_server):
    d = mk_site("E")
    finance = signed_in(d.lead).cookies[settings.SESSION_COOKIE_NAME].value
    with chromium() as browser:
        p = as_member(browser, ready_server, finance)
        p.goto(ready_server + "/settlements/new/")

        def fill(values):
            p.locator("[name=payer]").select_option(str(d.payer.pk))
            for k, v in values.items():
                f = p.locator(f'[name="{k}"]')
                if f.evaluate("e=>e.tagName") == "SELECT":
                    f.select_option(v)
                else:
                    f.fill(v)
            p.get_by_role("button", name="Preview entries").click()
            expect(p.locator("h1")).to_have_text("Review import")
            p.locator("input[name=checked]").check()
            p.get_by_role("button", name="Confirm and post").click()

        p.get_by_text("Add row", exact=True).click()
        expect(p.locator("input[name=count]")).to_have_value("2")
        p.get_by_text("Remove last", exact=True).click()
        fill(
            {
                "ref": "ADV-301",
                "source": "DOC-0301",
                "gross": "1500",
                "net": "1500",
                "r0_line": "LN-1",
                "r0_claim": "CLAIM-8",
                "r0_expected": "1600",
                "r0_basis": "contract",
                "r0_evidence": "DOC-21",
                "r0_gross": "1500",
                "r0_net": "1500",
            }
        )
        expect(p.locator("h1")).to_have_text("ADV-301")
        p.goto(ready_server + "/bank/new/")
        fill(
            {
                "source": "BANK-34",
                "net": "1500",
                "r0_transaction": "TX-1",
                "r0_amount": "1500",
                "r0_reference": "ADV-301",
            }
        )
        expect(p.locator("h1")).to_have_text("TX-1")
        form = p.locator("form[action*='/allocate/']")
        form.locator("[name=evidence]").fill("MAP-1")
        form.locator("[name=checked]").check()
        form.get_by_role("button", name="Confirm allocation").click()
        expect(p.locator(".page-head .badge")).to_have_text("Matched")
        p.goto(ready_server + "/reports/coverage/")
        p.locator("[name=payer]").select_option(str(d.payer.pk))
        for key, value in {
            "line_count": "1",
            "credit_count": "1",
            "advice_total": "1500",
            "cash_total": "1500",
            "evidence": "CHK-3",
        }.items():
            p.locator(f"input[name={key}]").fill(value)
        p.get_by_role("button", name="Verify and record").click()
        expect(p.locator(".notice.success")).to_contain_text("totals agree")
        p.context.close()
