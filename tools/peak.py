"""Bounded synthetic peak rehearsal. Requires a local, disposable sangam_peak database."""

import argparse
import csv
import io
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from urllib.parse import urlsplit

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "sangam.settings")
django.setup()

from bs4 import BeautifulSoup  # noqa: E402
from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402
from django.test import Client  # noqa: E402
from django.utils import timezone  # noqa: E402
from urllib3 import PoolManager  # noqa: E402

from desk.management.commands.seed_demo import people  # noqa: E402
from desk.models import Allocation, Issue, Membership, Organisation, Payer, Run, Site  # noqa: E402
from desk.services import approval, assurance, intake, ledger  # noqa: E402
from desk.services.base import audit, workspace  # noqa: E402

SITES = 25


def check_database():
    db = settings.DATABASES["default"]
    if (
        not settings.DEMO
        or db["NAME"] != "sangam_peak"
        or not (
            db.get("HOST") in ("127.0.0.1", "localhost")
            or str(db.get("OPTIONS", {}).get("host", db.get("HOST"))).startswith("/")
        )
    ):
        sys.exit("Use only a dedicated local PostgreSQL database called sangam_peak in demo mode.")
    if (
        Organisation.objects.filter(synthetic=False).exists()
        or Organisation.objects.exclude(name__startswith="Peak ").exists()
    ):
        sys.exit("Other data present. Use a clean test database.")


def batch(payer, number, stamp, *, history=False):
    rows = []
    for i in range(1, 101):
        exception = (not history and i % 10 == 0) or (number == 1 and i == 1)
        rows.append(
            dict(
                line=f"L-{i:03d}",
                claim=f"CL-{number:04d}{i:03d}",
                kind="initial",
                expected="1200" if exception else "1000",
                basis="contract",
                evidence=f"REF-{i:03d}",
                gross="1000",
                tax="0" if history else "100",
                adjustment="0",
                adjustment_type="none",
                prior_run="",
                prior_line="",
                net="1000" if history else "900",
                reason="short" if exception else "none",
            )
        )
    fields = dict(
        ref=f"AD-{number}",
        payer=str(payer.id),
        decision=stamp,
        received=stamp,
        source=f"SRC-{number}",
        count="100",
        gross="100000",
        net="100000" if history else "90000",
    )
    return fields, rows


@transaction.atomic
def populate_site(n, *, sign_history=False, current_batches=0):
    label = f"Peak {n:02d}"
    if Site.objects.filter(name=label).exists():
        return
    org = Organisation.objects.create(name=label, synthetic=True)
    site = Site.objects.create(name=label, organisation=org, account="INR-01", city="Pune")
    actors = people(site)
    billing, bank = actors["riya"], actors["kabir"]
    today = timezone.localdate()
    with workspace(site, write=True):
        payer = Payer.objects.create(site=site, code="SYN", name="Synthetic payer")
        for back in range(24, 0, -1):
            year, month = divmod(today.year * 12 + today.month - 1 - back, 12)
            stamp = date(year, month + 1, 1).isoformat()
            fields, rows = batch(payer, back, stamp, history=True)
            run = ledger.post(billing, intake.make_preview(billing, "advice", fields, rows))
            credit = ledger.post(
                bank,
                intake.make_preview(
                    bank,
                    "bank",
                    {
                        "count": "1",
                        "source": f"BANK-{back}",
                        "payer": str(payer.id),
                        "net": "100000",
                    },
                    [
                        {
                            "transaction": f"TX-{back}",
                            "amount": "100000",
                            "posted": stamp,
                            "value_date": stamp,
                            "reference": run.ref,
                        }
                    ],
                ),
            )
            # Fixture preparation only. Bulk matching bypasses interactive entry and its per-match audit.
            Allocation.objects.bulk_create(
                [
                    Allocation(
                        site=site,
                        credit=credit,
                        line=line,
                        maker=bank,
                        amount=line.net,
                        evidence=f"MAP-{back}",
                    )
                    for line in run.lines.all()
                ]
            )
            Issue.objects.filter(site=site, kind__in=("cash", "unapplied")).exclude(
                state="resolved"
            ).update(amount=0, state="resolved", outcome="balanced", action="closed")
            audit(
                bank,
                "fixture.matched",
                run,
                "Synthetic history only. One deposit against 100 lines.",
            )
            if sign_history:
                ledger.coverage(
                    bank,
                    {
                        "payer": payer.pk,
                        "start": stamp,
                        "end": stamp,
                        "evidence": f"CHECK-{back}",
                        "line_count": "100",
                        "advice_total": "100000",
                        "credit_count": "1",
                        "cash_total": "100000",
                    },
                )
                proposal = approval.propose_close(
                    billing, run, {"verified": "yes", "version": run.version}
                )
                approval.decide(actors["meera"], proposal, "approve")
        for i in range(current_batches):
            fields, rows = batch(payer, 100 + i, today.isoformat())
            ledger.post(billing, intake.make_preview(billing, "advice", fields, rows))
        report = assurance.verify(site)
        if (
            report["errors"]
            or report["counts"]["lines"] != 2400 + 100 * current_batches
            or report["counts"]["signed_runs"] != (24 if sign_history else 0)
        ):
            raise RuntimeError(report)
    print(label, report["counts"]["lines"], "synthetic lines checked", flush=True)


def populate(*, sign_history=False, current_batches=0):
    if Site.objects.exists():
        raise ValueError(
            "Start with an empty, migrated sangam_peak database for a reproducible fixture."
        )
    for n in range(SITES):
        populate_site(n + 1, sign_history=sign_history, current_batches=current_batches)


class Browser:
    """An authenticated synthetic HTTP client. It never connects beyond loopback."""

    def __init__(self, origin, member):
        self.origin = origin
        self.member = member
        self.client = PoolManager(num_pools=1, timeout=90, retries=False)
        app = Client()
        app.force_login(member.user)
        session = app.session
        session.update(
            {
                "assignment": str(member.id),
                "role_version": member.version,
                "signed": int(time.time()),
                "verified": int(time.time()),
            }
        )
        session.save()
        self.cookie = {settings.SESSION_COOKIE_NAME: session.session_key}

    def request(self, path, fields=None, *, redirect=False):
        from http.cookies import SimpleCookie

        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Local routes only")
        resp = self.client.request(
            "GET" if fields is None else "POST",
            self.origin + path,
            fields=fields,
            headers={
                "Cookie": "; ".join(f"{k}={value}" for k, value in self.cookie.items()),
                "Origin": self.origin,
            },
            redirect=False,
            retries=False,
        )
        for row in resp.headers.getlist("set-cookie"):
            jar = SimpleCookie()
            jar.load(row)
            self.cookie.update({k: m.value for k, m in jar.items()})
        if redirect and resp.status == 302:
            return resp.headers["location"]
        if resp.status != 200 or redirect:
            raise RuntimeError(f"{path} returned {resp.status}")
        return resp.data


def hidden(html, selector):
    form = BeautifulSoup(html, "html.parser").select_one(selector)
    if not form:
        raise RuntimeError("Expected signed form was unavailable.")
    return {f["name"]: f.get("value", "") for f in form.select("input[type=hidden][name]")}


def prepare_tasks(site, number, origin, correction):
    actors = {m.role: m for m in Membership.objects.filter(site=site).select_related("user")}
    user = Browser(origin, actors["billing"])
    observer = Browser(origin, actors["finance"])
    with workspace(site):
        fields, rows = batch(Payer.objects.get(site=site), number, timezone.localdate().isoformat())
        issue = Issue.objects.filter(site=site, kind="allowance", line__run__ref="AD-1").get()
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=intake.ADVICE_HEADER)
    writer.writeheader()
    writer.writerows(rows)
    fields.update(mode="file", batch=("advice.csv", buf.getvalue().encode(), "text/csv"))
    body = user.request("/settlements/new/?mode=file")
    fields.update(hidden(body, "form[enctype]"))

    def submit():
        preview = user.request("/settlements/new/", fields)
        final = hidden(preview, "form[action='/intake/confirm/']")
        location = user.request("/intake/confirm/", dict(final, checked="yes"), redirect=True)
        if fields["ref"].encode() not in user.request(location):
            raise RuntimeError("Saved advice was missing after redirect.")

    def read():
        html = observer.request("/")
        if site.name.encode() not in html:
            raise RuntimeError("Wrong site")

    work = [("import", submit), ("read", read)]
    if correction:
        detail = f"/exceptions/{issue.pk}/"
        # Only the assigned staff or a finance lead can change an item. Use the deputy.
        reviewer = Browser(origin, issue.deputy)
        form = hidden(reviewer.request(detail), f"form[action='{detail}update/']")
        update = dict(
            form,
            owner=str(issue.owner_id),
            deputy=str(issue.deputy_id),
            action="tariff",
            state="assigned",
            evidence="PROOF-8",
            next_date=timezone.localdate().isoformat(),
        )

        def change():
            result = reviewer.request(detail + "update/", update, redirect=True)
            if result != detail:
                raise RuntimeError("Review update failed.")

        work.append(("update", change))
    return work


def exercise(origin, number, *, active_sites=SITES, update_each=False):
    if (
        origin != settings.ORIGIN
        or urlsplit(origin).hostname != "127.0.0.1"
        or urlsplit(origin).scheme != "http"
    ):
        raise ValueError("Use the loopback demo origin.")
    sites = list(Site.objects.order_by("name"))
    if len(sites) != SITES or not 1000 <= number < 10000:
        raise ValueError("Prepare 25 sites and use a unique four-digit rehearsal number.")
    if not 1 <= active_sites <= SITES:
        raise ValueError("Select between one and 25 active sites.")
    tasks = []
    for ix, site in enumerate(sites[:active_sites]):
        with workspace(site):
            if Run.objects.filter(site=site, ref=f"AD-{number}").exists():
                raise ValueError("Use a new rehearsal number.")
        tasks.extend(prepare_tasks(site, number, origin, update_each or ix % 5 == 0))
    barrier = Barrier(len(tasks))

    def timed(task):
        kind, fn = task
        barrier.wait(timeout=30)
        start = time.perf_counter()
        problem = None
        try:
            fn()
        except Exception as exc:
            problem = str(exc)[:170]
        return kind, round(time.perf_counter() - start, 3), problem

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        observations = list(pool.map(timed, tasks))
    results = {
        "run": number,
        "active_sites": active_sites,
        "update_each": update_each,
        "seconds": {},
        "failures": [],
    }
    for kind in ("import", "read", "update"):
        values = sorted(
            elapsed for name, elapsed, error in observations if name == kind and not error
        )
        results["failures"].extend(
            [
                {"activity": kind, "error": error}
                for name, t, error in observations
                if name == kind and error
            ]
        )
        if values:
            results["seconds"][kind] = {
                "completed": len(values),
                "p50": values[math.ceil(0.5 * len(values)) - 1],
                "p95": values[math.ceil(0.95 * len(values)) - 1],
                "maximum": max(values),
                "observations": values,
            }
    print(json.dumps(results), flush=True)
    return 1 if results["failures"] else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("populate", "exercise"))
    parser.add_argument("--number", type=int, default=1001)
    parser.add_argument("--active-sites", type=int, choices=range(1, SITES + 1), default=SITES)
    parser.add_argument("--update-each", action="store_true")
    parser.add_argument(
        "--sign-history",
        action="store_true",
        help="Approve 24 historical runs per site during population.",
    )
    parser.add_argument(
        "--current-batches",
        type=int,
        choices=range(21),
        default=0,
        help="Additional open 100-line batches per site during population.",
    )
    parsed = parser.parse_args()
    check_database()
    if parsed.action == "populate":
        populate(sign_history=parsed.sign_history, current_batches=parsed.current_batches)
    else:
        if parsed.sign_history or parsed.current_batches:
            parser.error("Use --sign-history and --current-batches only with populate.")
        sys.exit(
            exercise(
                settings.ORIGIN,
                parsed.number,
                active_sites=parsed.active_sites,
                update_each=parsed.update_each,
            )
        )
