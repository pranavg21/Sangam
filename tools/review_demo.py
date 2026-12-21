"""Read-only browser audit. Run only against a local seeded demo."""

import argparse
import json
import os
import re
import shutil
from urllib.parse import urlsplit

from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import sync_playwright


def review(origin):
    assert urlsplit(origin).hostname in ("127.0.0.1", "localhost", "::1")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH") or shutil.which("chromium"),
            headless=True,
        )
        page = browser.new_page(locale="en-IN", bypass_csp=False)
        page.set_default_timeout(6000)
        browser_errors = []
        page.on("pageerror", lambda e: browser_errors.append(str(e)))
        page.on(
            "response", lambda r: browser_errors.append(str(r.status)) if r.status >= 400 else None
        )
        page.goto(origin + "/")
        assert page.locator(".demo-label").count() == 1, "A fictional workspace is required."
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
        print(
            json.dumps({"pages": len(urls), "issues": issues, "errors": browser_errors}, indent=2)
        )
        browser.close()
        return not issues and not browser_errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", default="http://127.0.0.1:3000")
    raise SystemExit(0 if review(parser.parse_args().origin.rstrip("/")) else 1)
