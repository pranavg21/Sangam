"""Check a local seeded demo. Only --check-pdf records an export in the demo."""

import argparse
import json
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import sync_playwright


def check_pdf(page, origin):
    from pypdf import PdfReader

    page.goto(origin + "/search/?q=ADV-2045")
    page.get_by_text("ADV-2045", exact=True).click()
    if page.locator(".demo-label").count() != 1 or not page.url.startswith(origin + "/"):
        raise RuntimeError("Only a fictional, local workspace can issue a test copy.")
    with page.expect_download(timeout=15000) as download:
        page.get_by_role("button", name="PDF", exact=True).click()
    if download.value.suggested_filename != "sangam-close-ADV-2045.pdf":
        raise RuntimeError("Unexpected settlement download.")
    document = PdfReader(Path(download.value.path()))
    if not document.pages:
        raise RuntimeError("The demo PDF is empty.")
    for sheet in document.pages:
        text = sheet.extract_text()
        if not all(
            v in text for v in ("ADV-2045", "FICTIONAL DATA", "Snapshot SHA-256", "Export ID")
        ):
            raise RuntimeError("The demo PDF is missing its identity, digest or fiction label.")
    print("Verified the signed fictional PDF.", flush=True)


def review(origin, *, download=False):
    url = urlsplit(origin)
    if (
        url.scheme != "http"
        or url.hostname not in ("127.0.0.1", "localhost", "::1")
        or url.username is not None
        or url.path
        or url.query
        or url.fragment
    ):
        raise ValueError("Specify an HTTP loopback origin without a path or credentials.")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or shutil.which("chromium"),
            headless=True,
        )
        page = browser.new_page(locale="en-IN", bypass_csp=False)
        page.set_default_timeout(6000)
        page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
            ),
        )
        browser_errors = []
        page.on("pageerror", lambda e: browser_errors.append(str(e)))
        page.on(
            "response", lambda r: browser_errors.append(str(r.status)) if r.status >= 400 else None
        )
        page.goto(origin + "/")
        if page.locator(".demo-label").count() != 1:
            raise RuntimeError("A fictional workspace is required.")
        urls = [
            "/",
            "/settlements/",
            "/settlements/new/",
            "/settlements/new/?mode=file",
            "/bank/",
            "/bank/new/",
            "/exceptions/",
            "/approvals/",
            "/reports/",
            "/reports/coverage/",
            "/agreements/",
            "/agreements/new/",
            "/team/",
            "/activity/",
            "/guide/",
            "/search/?q=2048",
        ]
        known = set()
        issues = []
        axe = Axe()
        for url in urls:
            result = page.goto(origin + url)
            print(url, result.status, page.title(), flush=True)
            if result.status != 200 or not page.url.endswith(url):
                issues.append((url, "unexpected response"))
                continue
            links = page.locator("main a[href]").evaluate_all("(items)=>items.map(a=>a.pathname)")
            for link in links:
                if re.fullmatch(r"/[a-z]+/[a-f0-9-]{36}/(?:review/)?", link):
                    pattern = re.sub("[0-9a-f-]{36}", "id", link)
                    if pattern not in known:
                        known.add(pattern)
                        urls.append(link)
            for width in (320, 390, 768, 1024, 1440):
                page.set_viewport_size({"width": width, "height": 920})
                page.evaluate("document.fonts.ready")
                overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                if overflow:
                    issues.append((url, "overflow", width, overflow))
            for v in axe.run(page).response["violations"]:
                for node in v["nodes"]:
                    issues.append(
                        (
                            url,
                            v["id"],
                            v["impact"],
                            len(v["nodes"]),
                            node["target"],
                            node.get("failureSummary", "")[:320],
                        )
                    )
        if download and not issues and not browser_errors:
            check_pdf(page, origin)
        print(
            json.dumps({"pages": len(urls), "issues": issues, "errors": browser_errors}, indent=2)
        )
        browser.close()
        return not issues and not browser_errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:3000")
    parser.add_argument(
        "--check-pdf",
        action="store_true",
        help="Download an approved synthetic PDF and record one export in the disposable demo.",
    )
    args = parser.parse_args()
    raise SystemExit(0 if review(args.origin.rstrip("/"), download=args.check_pdf) else 1)
