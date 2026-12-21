"""The public guide is independent of Django, user credentials and network services."""

import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import expect, sync_playwright

TOUR = Path(__file__).resolve().parents[1] / "docs"
ASSETS = {
    "index.html",
    "tour.css",
    "tour.js",
    "images/mark.svg",
    "images/inter.woff2",
    "images/overview.png",
    "images/settlement.png",
}


@pytest.mark.browser
def test_public_walkthrough_is_self_contained_and_balances_in_either_order():
    unexpected = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or shutil.which("chromium"),
            headless=True,
        )
        page = browser.new_page(locale="en-IN")

        def local(route):
            url = urlsplit(route.request.url)
            resource = url.path.removeprefix("/Sangam/") or "index.html"
            if (
                url.hostname != "preview.invalid"
                or resource not in ASSETS
                or route.request.method != "GET"
            ):
                unexpected.append("external request")
                return route.abort()
            route.fulfill(path=TOUR / resource)

        page.route("**/*", local)
        page.on("pageerror", lambda error: unexpected.append(type(error).__name__))
        page.goto("https://preview.invalid/Sangam/")
        for width in (320, 390, 768, 1024, 1440):
            page.set_viewport_size({"width": width, "height": 920})
            page.evaluate("document.fonts.ready")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        a, b = page.locator("#deposit-a"), page.locator("#deposit-b")
        for first, second, open_first in ((a, b, "₹17,500"), (b, a, "₹25,000")):
            first.focus()
            first.press("Space")
            expect(page.locator("#open")).to_have_text(open_first)
            second.click()
            expect(page.locator("#matched")).to_have_text("₹42,500")
            expect(page.locator("#a-paid")).to_have_text("₹27,000")
            expect(page.locator("#b-paid")).to_have_text("₹15,500")
            expect(page.locator("#open")).to_have_text("₹0")
            expect(page.locator("#result-text")).to_contain_text("₹2,000")
            second.click()
            expect(page.locator("#open")).to_have_text(open_first)
            page.locator("#reset").click()
            expect(page.locator("#matched")).to_have_text("₹0")
        page.locator("summary").click()
        expect(page.locator("details")).to_contain_text("₹32,000")
        violations = Axe().run(page).response["violations"]
        assert [v["id"] for v in violations] == []
        assert not unexpected
        browser.close()
