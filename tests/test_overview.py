"""Consistent dashboard reads, period boundaries, and batched source controls."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import DatabaseError, connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from desk.models import Credit, Issue, Payer, Run
from desk.services import approval
from desk.services.base import digest, workspace
from desk.services.ledger import period_controls
from desk.views import overview

from .conftest import advice, cover, credit, date_for, match, row, signed_in, using_app


def cards(response):
    assert response.status_code == 200
    return {r["key"]: r["value"] for r in response.context["cards"]}


def test_consistent_overview_during_payment(desk, monkeypatch):
    """A write commits after the chart is read. It must wait until the next view to appear."""
    client = signed_in(desk.lead)

    def make_payment():
        try:
            with using_app(), workspace(desk.site, write=True):
                credit(desk, "225.19")
        finally:
            connections.close_all()

    old = overview.day_totals

    def mid_request(*args):
        result = old(*args)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(make_payment).result(timeout=15)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(overview, "day_totals", mid_request)
        before = cards(client.get("/"))
    assert before["cash"] == before["unapplied"] == 0
    after = cards(client.get("/"))
    assert after["cash"] == after["unapplied"] == 22519


def test_snapshot_cannot_be_used_as_writer_or_nested(desk):
    with pytest.raises(RuntimeError), workspace(desk.site, write=True, snapshot=True):
        pass
    with workspace(desk.site):
        with pytest.raises(RuntimeError), workspace(desk.site, snapshot=True):
            pass
    with pytest.raises(DatabaseError), workspace(desk.site, snapshot=True):
        Credit.objects.filter(site=desk.site).update(voided=True)
    with workspace(desk.site, write=True):
        assert credit(desk, "1").amount == 100


def test_daily_and_previous_totals_and_filters(desk):
    with workspace(desk.site, write=True):
        advice(desk, "1", age=7)
        advice(desk, "2", age=6)
        first = advice(desk, "3", age=0)
        advice(desk, "4", age=0)
        advice(desk, "5", age=0, payer=desk.second)
        credit(desk, "0.01", "2", age=14)
        credit(desk, "5100", "3", age=7)
        one = credit(desk, "10000", "4")
        credit(desk, "200", "5")
        credit(desk, "9000", "6", payer=desk.second)
        match(desk, one, first.lines.get(), 999_999)
    client = signed_in(desk.lead)
    response = client.get("/", {"period": "7", "payer": str(desk.payer.pk)})
    assert cards(response) == {
        "advised": 8_100_000,
        "cash": 1_020_000,
        "outstanding": 7_100_001,
        "unapplied": 20_001,
    }
    assert response.context["total"] == {
        "advised": 8_100_000,
        "allowed": 9_000_000,
        "cash": 1_020_000,
        "lines": 3,
        "entries": 2,
        "adjustment": 0,
        "tax": 900_000,
    }
    assert [row["change"] for row in response.context["cards"][:2]] == ["200.0%", "100.0%"]
    all_payers = client.get("/", {"period": "7"})
    assert cards(all_payers)["cash"] == 1_920_000
    assert all_payers.context["total"]["lines"] == 4
    today = date_for(0)
    custom = client.get("/", {"period": "custom", "from": today, "to": today})
    assert custom.context["total"]["lines"] == 3
    assert custom.context["total"]["entries"] == 3


@pytest.fixture
def many_payers(sites):
    d = sites[0]
    # Payer setup is administrative. All reads, imports and checks use the restricted role.
    with workspace(d.site, write=True):
        payers = Payer.objects.bulk_create(
            [Payer(site=d.site, code=f"P{i:02d}", name=f"Site payer {i}") for i in range(33)]
        )
    with using_app(), workspace(d.site, write=True):
        yield d, payers


def test_each_coverage_keeps_its_own_window_and_legacy_digest(many_payers):
    d, payers = many_payers
    a = advice(d)
    b = credit(d)
    second = credit(d, "100", "2", age=3, payer=d.second)
    cover(d, older=6)
    cover(d, payer=d.second, older=3, newer=1)
    advice(d, "3", payer=d.second)  # outside the second payer's signed interval
    quiet, unchecked = payers[:2]
    cover(d, quiet, older=5)
    cohort = [d.payer, d.second, quiet, unchecked]
    with CaptureQueriesContext(connection) as captured:
        results = overview.coverage_states(d.site, cohort)
    assert len(captured) == 3
    assert [s["state"] for s in results] == ["Current", "Check today", "Current", "Unchecked"]
    assert results[0]["item"].fingerprint == digest(
        [[(a.pk, 1, a.net_control, a.fingerprint)], [(b.pk, b.amount)]]
    )
    assert results[1]["item"].fingerprint == digest([[], [(second.pk, second.amount)]])
    assert results[2]["item"].fingerprint == digest([[], []])
    credit(d, "90", "4", age=1, payer=d.second)
    assert [s["state"] for s in overview.coverage_states(d.site, cohort)] == [
        "Current",
        "Changed",
        "Current",
        "Unchecked",
    ]


def test_bounded_groups_of_disjoint_periods(many_payers):
    d, payers = many_payers
    today = timezone.localdate()
    windows = {payer.pk: (today - timedelta(days=i), today) for i, payer in enumerate(payers)}
    credit(d, "12.98", "8", payer=payers[-1], age=32)
    with CaptureQueriesContext(connection) as captured:
        result = period_controls(d.site, windows)
    assert len(captured) == 4
    assert len(result) == 33
    assert sum(item["cash_total"] for item in result.values()) == 1298
    assert result[payers[-1].pk]["credit_count"] == 1


def test_overview_links_use_the_visible_period_and_payer(desk):
    from urllib.parse import parse_qs, urlsplit

    from bs4 import BeautifulSoup

    client = signed_in(desk.lead)
    with workspace(desk.site, write=True):
        advice(desk, age=45)
        advice(desk, "2", age=2)
    for params in (
        {},
        {"period": "7", "payer": str(desk.payer.pk)},
        {"period": "custom", "from": date_for(10), "to": date_for(), "payer": str(desk.payer.pk)},
    ):
        page = client.get("/", params)
        soup = BeautifulSoup(page.content, "html.parser")
        links = soup.select("a.kpi, a[title^='Runs with'], a[aria-label='Explore match status']")
        assert len(links) >= 8
        for link in links:
            query = parse_qs(urlsplit(link["href"]).query)
            for key, value in {"period": "30", **params}.items():
                assert query[key] == [value]
        drill = client.get(soup.select_one("a[aria-label='Explore match status']")["href"])
        assert [run.ref for run in drill.context["records"]] == ["AD-2"]


def test_matching_ring_does_not_round_to_an_unearned_endpoint():
    from desk.charts import ring

    for counts, expected in [
        ((199, 1, 0), "99.5"),
        ((10000, 0, 1), ">99.9"),
        ((1, 5000, 0), "<0.1"),
        ((1, 0, 0), "100"),
        ((0, 2, 0), "0"),
    ]:
        assert ring(counts)[0]["percent"] == expected


def test_reports_bank_credit_settlements_and_export_limit(desk, monkeypatch):
    with workspace(desk.site, write=True):
        r1 = advice(desk, "1", rows=[row("1", claim="CL-1")])
        c1 = credit(desk, "27000", "1", ref="AD-1")
        match(desk, c1, r1.lines.get(), 2_700_000)
        r2 = advice(desk, "2", rows=[row("2", claim="CL-2", expected="")])
        c2 = credit(desk, "30000", "2", ref="AD-2")
        match(desk, c2, r2.lines.get(), 1_000_000)
        r3 = advice(desk, "3", rows=[row("3", claim="CL-3")])
        c_unmatched = credit(desk, "5000", "3", ref="AD-2")
        c_void = credit(desk, "2000", "4", ref="AD-4")
        void_req = approval.propose_change(
            desk.accounts, "void", c_void, {"version": c_void.version, "evidence": "VD-4"}
        )
        approval.decide(desk.lead, void_req, "approve")
        advice(desk, "4", rows=[row(f"4{i:02d}") for i in range(16)])
        assert Issue.objects.filter(site=desk.site).exclude(state="resolved").count() > 15
    client = signed_in(desk.lead)
    rep1 = client.get("/reports/", {"period": "7"})
    assert rep1.status_code == 200
    assert rep1.context["matched"] == 3_700_000
    assert rep1.context["unknown"] == 1
    assert len(rep1.context["queue"]) == 15
    assert rep1.context["queue_count"] > 15
    seen = [item.pk for item in rep1.context["queue"]]
    total = rep1.context["queue_count"]
    for number in range(2, (total + 14) // 15 + 1):
        page = client.get("/reports/", {"period": "7", "handoff_page": str(number)})
        assert page.status_code == 200
        assert len(page.context["queue"]) == min(15, total - len(seen))
        seen.extend(item.pk for item in page.context["queue"])
    with workspace(desk.site):
        outstanding = Issue.objects.filter(site=desk.site).exclude(state="resolved")
        assert len(seen) == total == len(set(seen))
        assert set(seen) == set(outstanding.values_list("pk", flat=True))
    ack = client.post(
        "/reports/handoff/",
        {
            "operation": uuid4(),
            "acting_as": desk.lead.id,
            "signature": rep1.context["signature"],
            "checked": "yes",
        },
    )
    assert ack.status_code == 302
    assert client.get("/reports/", {"period": "7"}).context["acknowledged"]
    for tab, expected_tokens in (
        ("open", {"TX-2", "TX-3"}),
        ("matched", {"TX-1"}),
        ("partial", {"TX-2"}),
        ("unmatched", {"TX-3"}),
        ("void", {"TX-4"}),
    ):
        resp = client.get("/bank/", {"match": tab})
        assert resp.status_code == 200
        assert {c.token for c in resp.context["records"]} == expected_tokens
    cand = client.get(f"/bank/{c_unmatched.pk}/")
    assert cand.status_code == 200
    assert cand.context["page"].object_list[0].run_id == r2.pk
    for m_key, expected_ref in (
        ("full", r1.ref),
        ("partial", r2.ref),
        ("none", r3.ref),
        ("open", r2.ref),
    ):
        s_resp = client.get("/settlements/", {"match": m_key})
        assert s_resp.status_code == 200
        assert expected_ref in {r.ref for r in s_resp.context["records"]}
    from desk.views import reports as reports_view

    monkeypatch.setattr(
        reports_view.queries,
        "summarize_many",
        lambda *args: pytest.fail("Should not hydrate runs above 10,000 rows"),
    )
    with monkeypatch.context() as m:
        from django.db.models.query import QuerySet

        orig_count = QuerySet.count
        m.setattr(
            QuerySet,
            "count",
            lambda self: 10001 if self.model.__name__ == "Line" else orig_count(self),
        )
        over = client.post(
            "/reports/export/advice/",
            {"operation": uuid4(), "acting_as": desk.lead.id, "period": "7"},
        )
        assert over.status_code == 400
    with workspace(desk.site):
        assert Run.objects.filter(site=desk.site).exists()
