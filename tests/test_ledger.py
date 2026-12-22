import pytest
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction

from desk.models import Allocation, Audit, Claim, Close, Credit, Issue, Run
from desk.queries import close_evidence, run_summary
from desk.services import approval as actions
from desk.services import ledger
from desk.services.base import Conflict, Invalid, digest

from .conftest import advice, cover, credit, match, row


def test_two_cases_and_approved_recovery_lifecycle(current):
    d = current
    prior = advice(
        d, "10", rows=[row("10", expected="1000", gross="1000", tax="0", net="1000")], age=5
    )
    match(d, credit(d, "1000", "10", age=4), prior.lines.get(), 100000)
    run = advice(
        d,
        rows=[
            row(),
            row(
                "2",
                expected="18000",
                gross="18000",
                tax="1800",
                net="15500",
                adjustment="-700",
                adjustment_type="offset",
                prior_run="AD-10",
                prior_line="LN-10",
            ),
        ],
    )
    a, b = run.lines.all()
    c1 = credit(d, "25000")
    c2 = credit(d, "17500", "2")
    match(d, c1, a, 2_500_000)
    assert run_summary(d.site, run.pk).open_cash == 1_750_000
    match(d, c2, a, 200_000)
    match(d, c2, b, 1_550_000)
    run = run_summary(d.site, run.pk)
    assert (run.expected, run.gross_control, run.tax, run.adjustments) == (
        5_000_000,
        4_800_000,
        480_000,
        -70000,
    )
    assert (run.open_cash, run.balance, run.received_cash, run.difference) == (
        0,
        0,
        4_250_000,
        200_000,
    )
    with pytest.raises(Invalid, match="coverage"):
        close_evidence(d.site, run)
    cover(d)
    req = actions.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    assert len(req.payload["exceptions"]) == 4
    actions.decide(d.lead, req, "approve")
    run.refresh_from_db()
    assert run.status == "exceptions"
    close = Close.objects.get(run=run)
    assert close.digest == digest(close.snapshot)
    from io import BytesIO

    from pypdf import PdfReader

    from desk.exports import close_pdf

    exported = PdfReader(BytesIO(close_pdf(d.lead, close).content))
    signed_text = " ".join(page.extract_text() for page in exported.pages)
    assert signed_text.count("-₹700") == 3
    assert "₹42,500" in signed_text and "₹2,000" in signed_text
    assert close.snapshot["allowance_gap"] == 200000
    assert close.snapshot["lines"][0]["links"][1]["maker"] == d.accounts.name
    fix = actions.propose_change(
        d.billing,
        "expectation",
        a.claim,
        {"version": 1, "expected": "31500", "reason": "exclusion", "evidence": "PROOF-500"},
    )
    actions.decide(d.lead, fix, "approve")
    run.refresh_from_db()
    assert run.status == "review"
    allow = Issue.objects.get(line=a, kind="allowance")
    assert allow.amount == 150000
    extra = advice(
        d,
        "3",
        rows=[
            row(
                "3",
                claim="CL-1",
                kind="supplement",
                expected="",
                gross="1500",
                tax="150",
                net="1350",
            )
        ],
    )
    allow.refresh_from_db()
    assert allow.amount == 0 and not actions.confirmed_payment(allow)
    match(d, credit(d, "1350", "3"), extra.lines.get(), 135000)
    assert actions.confirmed_payment(allow)
    resolved = actions.propose_change(
        d.billing,
        "resolve",
        allow,
        {"outcome": "paid", "version": allow.version, "evidence": "PAY-3"},
    )
    actions.decide(d.lead, resolved, "approve")
    allow.refresh_from_db()
    assert allow.state == "resolved"
    advice(
        d,
        "4",
        rows=[
            row(
                "4",
                expected="1000",
                gross="1000",
                tax="0",
                net="400",
                adjustment="-600",
                adjustment_type="clawback",
                prior_run="AD-1",
                prior_line="LN-1",
            )
        ],
    )
    allow.refresh_from_db()
    assert allow.state == "review" and allow.outcome == ""
    close.refresh_from_db()
    assert close.snapshot["lines"][0]["expected"] == 3_200_000
    assert close.snapshot["net"] == 4_250_000


def test_retry_limits_and_reversal(current):
    d = current
    run = advice(d)
    line = run.lines.get()
    cash = credit(d)
    effect = match(d, cash, line, 2_600_000)
    with pytest.raises(Conflict):
        ledger.allocate(d.accounts, cash.pk, line.pk, 1000, "PROOF-1", 1, 1)
    with pytest.raises(Invalid):
        match(d, cash, line, 100_001)
    with pytest.raises(Invalid):
        match(d, cash, line, -100)
    with pytest.raises(PermissionDenied):
        match(d, cash, line, 100, d.billing)
    cover(d)
    run.refresh_from_db()
    pending = actions.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    request = actions.propose_change(d.accounts, "reversal", effect, {"evidence": "REV-1"})
    actions.decide(d.deputy, request, "approve")
    pending.refresh_from_db()
    assert pending.state == "stale"
    assert ledger.remaining(line) == 2700000 and ledger.remaining(cash) == 2700000
    assert Allocation.objects.count() == 2
    with pytest.raises(Conflict):
        ledger.reverse(d.lead, effect, "REV-1")


def test_incompatible_payer_and_database_limits(current):
    d = current
    line = advice(d).lines.get()
    c = credit(d, payer=d.second)
    with pytest.raises(Invalid, match="same payer"):
        match(d, c, line, 100)
    with pytest.raises(DatabaseError), transaction.atomic():
        Allocation.objects.create(
            site=d.site, credit=c, line=line, maker=d.accounts, amount=100, evidence="PF-1"
        )
    c = credit(d, "150", "2")
    with pytest.raises(DatabaseError), transaction.atomic():
        Allocation.objects.create(
            site=d.site, credit=c, line=line, maker=d.accounts, amount=15001, evidence="PF-1"
        )
    assert Allocation.objects.count() == 0
    with pytest.raises(DatabaseError), transaction.atomic():
        Credit.objects.filter(id=c.id).update(amount=1)
    with pytest.raises(DatabaseError), transaction.atomic():
        Audit.objects.all().delete()


def test_close_denies_self_and_stale_source(current):
    d = current
    run = advice(d, actor=d.lead)
    cover(d)
    req = actions.propose_close(d.deputy, run, {"version": run.version, "verified": "yes"})
    with pytest.raises(Invalid, match="different finance"):
        actions.decide(d.deputy, req, "approve")
    with pytest.raises(Invalid, match="different finance"):
        actions.decide(d.lead, req, "approve")
    credit(d, "50")
    actions.decide(d.boss, req, "approve")
    req.refresh_from_db()
    assert req.state == "stale" and not Close.objects.exists()


def test_void_replacement_and_unknown(current):
    d = current
    run = advice(d, rows=[row(expected="")])
    item = Issue.objects.get(kind="allowance")
    assert item.amount is None
    with pytest.raises(Invalid, match="expectation"):
        actions.propose_change(
            d.billing,
            "resolve",
            item,
            {"version": 1, "evidence": "PROOF-1", "outcome": "explained"},
        )
    void = actions.propose_change(d.billing, "cancel", run, {"version": 1, "evidence": "PF-1"})
    actions.decide(d.lead, void, "approve")
    run.refresh_from_db()
    assert run.status == "void"
    replace = advice(d, "2", rows=[row(expected="")], replaces=run.ref)
    assert replace.replaces == run and Run.objects.count() == 2
    with pytest.raises(Conflict):
        advice(d, "3", rows=[row(expected="")], replaces=run.ref)
    assert not Issue.objects.filter(line__run=run).exclude(state="resolved").exists()


def test_debit_direction_and_no_netting(current):
    d = current
    prior = advice(d, age=5)
    second = advice(
        d,
        "2",
        rows=[
            row(
                "2",
                gross="0",
                expected="0",
                tax="0",
                adjustment="-500",
                adjustment_type="clawback",
                net="-500",
                prior_run=prior.ref,
                prior_line="LN-1",
            ),
            row("3", gross="500", expected="500", tax="0", net="500"),
        ],
    )
    result = run_summary(d.site, second.pk)
    assert result.balance == 0 and result.open_cash == 100000
    entry = credit(d, "-500", "4")
    match(d, entry, second.lines.get(token="LN-2"), -50_000)
    assert run_summary(d.site, second.pk).open_cash == 50_000


def test_quiet_days_supported(current):
    d = current
    cov = cover(d)
    assert cov.line_count == cov.cash_total == 0
    with pytest.raises(Invalid, match="differs"):
        ledger.coverage(
            d.lead,
            {
                "start": str(cov.start),
                "end": str(cov.end),
                "payer": d.payer.id,
                "line_count": "1",
                "credit_count": "0",
                "cash_total": "0",
                "advice_total": "0",
                "evidence": "REF-1",
            },
        )


def test_large_advice_summary_keeps_all_evidence_and_bounded_queries(current):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from desk.models import Line
    from desk.queries import cash_summaries
    from desk.services import assurance, reviews

    d = current
    records = [row(str(index)) for index in range(1, 101)]
    with CaptureQueriesContext(connection) as captured:
        run = advice(d, rows=records)
    assert len(captured) < 42
    assert Line.objects.count() == 100
    with CaptureQueriesContext(connection) as captured:
        first, total, urgent = reviews.first_reviews(reviews.review_rows(d.site), 4)
    assert len(captured) == 2 and len(first) == 4
    assert total == 300 and urgent == 100
    assert all(q.kind == "allowance" for q in first)
    summary = cash_summaries(d.site, Run.objects.filter(site=d.site))[0]
    assert summary.unmatched == 100 and summary.open_cash == 270_000_000
    cover(d)
    snapshot = close_evidence(d.site, run)
    assert len(snapshot["lines"]) == 100 and len(snapshot["exceptions"]) == 300
    assert not assurance.verify(d.site)["errors"]


def test_source_verifier_and_bank_preparer_cannot_approve_close(current):
    from desk.services import intake

    from .conftest import date_for

    d = current
    run = advice(d)
    stamp = date_for()
    bank = ledger.post(
        d.lead,
        intake.make_preview(
            d.lead,
            "bank",
            {"count": "1", "payer": d.payer.id, "source": "SRC-91", "net": "27000"},
            [
                {
                    "transaction": "TX-91",
                    "amount": "27000",
                    "posted": stamp,
                    "value_date": stamp,
                    "reference": run.ref,
                }
            ],
        ),
    )
    match(d, bank, run.lines.get(), 2_700_000)
    ledger.coverage(
        d.deputy,
        {
            "payer": d.payer.id,
            "start": stamp,
            "end": stamp,
            "line_count": "1",
            "advice_total": "27000",
            "credit_count": "1",
            "cash_total": "27000",
            "evidence": "COV-23",
        },
    )
    run.refresh_from_db()
    req = actions.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    for actor in (d.lead, d.deputy):
        with pytest.raises(Invalid, match="different finance"):
            actions.decide(actor, req, "approve")
    actions.decide(d.boss, req, "approve")
    assert Close.objects.filter(run=run).exists()


def test_void_partial_replacement_adjusted_claim_and_cancel_checks(current):
    d = current
    run1 = advice(d, "1", rows=[row("1", claim="CL-1"), row("2", claim="CL-2")])
    void1 = actions.propose_change(d.accounts, "cancel", run1, {"version": 1, "evidence": "VD-1"})
    actions.decide(d.lead, void1, "approve")
    claim1 = Claim.objects.get(site=d.site, token="CL-1")
    rev = actions.propose_change(
        d.billing,
        "expectation",
        claim1,
        {
            "version": claim1.version,
            "expected": "35000",
            "reason": "correction",
            "evidence": "AJ-1",
        },
    )
    actions.decide(d.lead, rev, "approve")
    with pytest.raises(Conflict, match="expectation"):
        advice(d, "2", rows=[row("1", claim="CL-1", expected="34000")], replaces=run1.ref)
    assert not Run.objects.filter(site=d.site, ref="AD-2").exists()
    run2 = advice(
        d, "2", rows=[row("1", claim="CL-1", expected="35000", basis="contract")], replaces=run1.ref
    )
    claim1.refresh_from_db()
    assert run2.replaces == run1 and claim1.basis == Claim.Basis.ADJUSTED
    run3 = advice(d, "3", rows=[row("2", claim="CL-2")])
    assert run3.lines.get().claim.token == "CL-2"
    with pytest.raises(Conflict, match="initial"):
        advice(d, "4", rows=[row("1", claim="CL-1")])
    base = advice(d, "5", rows=[row("5", claim="CL-5")])
    supp = advice(
        d,
        "6",
        rows=[
            row("6", claim="CL-5", kind="supplement", expected="", gross="500", tax="0", net="500")
        ],
    )
    base.refresh_from_db()
    with pytest.raises(Invalid, match="supplements"):
        actions.propose_change(
            d.accounts, "cancel", base, {"version": base.version, "evidence": "VD-2"}
        )
    void_supp = actions.propose_change(
        d.accounts, "cancel", supp, {"version": supp.version, "evidence": "VD-3"}
    )
    actions.decide(d.lead, void_supp, "approve")
    supp.refresh_from_db()
    assert supp.status == "void"


def test_late_receipt_multi_window_coverage_and_overlapping_totals(current):
    from decimal import Decimal
    from io import BytesIO

    from pypdf import PdfReader

    from desk.exports import close_pdf

    from .conftest import date_for

    d = current
    run = advice(d, "1", age=120)
    line = run.lines.get()
    # Two receipts spanning >92 days from advice receipt force multi-window coverage.
    mid = credit(d, "10000", "1", age=110, ref=run.ref)
    late = credit(d, "17000", "2", age=0, ref=run.ref)
    match(d, mid, line, 1_000_000)
    match(d, late, line, 1_700_000)
    assert ledger.coverage_windows(run) == []
    with pytest.raises(Invalid, match="coverage"):
        close_evidence(d.site, run)

    def verify_window(actor, older, newer, evidence):
        values = ledger.control_values(d.site, d.payer, date_for(older), date_for(newer))
        fields = {
            "payer": d.payer.id,
            "start": date_for(older),
            "end": date_for(newer),
            "evidence": evidence,
        }
        fields.update(
            {
                k: str(v) if k.endswith("count") else f"{Decimal(v) / 100:.2f}"
                for k, v in values.items()
                if k != "fingerprint"
            }
        )
        return ledger.coverage(actor, fields)

    advice(
        d,
        "2",
        age=115,
        rows=[row("2", claim="CL-2", expected="1000", gross="1000", tax="0", net="1000")],
    )
    # COV-120 and COV-110 intentionally overlap on day 115 so union totals must not double-count.
    verify_window(d.accounts, 120, 115, "COV-120")
    verify_window(d.accounts, 115, 110, "COV-110")
    verify_window(d.lead, 0, 0, "COV-0")
    run.refresh_from_db()
    snap = close_evidence(d.site, run)
    assert len(snap["coverage"]["windows"]) == 3
    assert snap["coverage"]["line_count"] == 2
    assert snap["coverage"]["bank_count"] == 2
    assert str(d.accounts.user_id) in snap["preparers"]
    assert str(d.lead.user_id) in snap["preparers"]
    req = actions.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    with pytest.raises(Invalid, match="different finance"):
        actions.decide(d.lead, req, "approve")
    actions.decide(d.boss, req, "approve")
    close = Close.objects.get(run=run)
    exported = PdfReader(BytesIO(close_pdf(d.boss, close).content))
    signed_text = " ".join(page.extract_text() for page in exported.pages)
    assert "COV-120" in signed_text and "COV-110" in signed_text and "COV-0" in signed_text


def test_offset_stales_pending_cancel_and_void_clawback_notes_allowance(current):
    d = current
    prior = advice(d, "1", age=5)
    prior_line = prior.lines.get()
    cancel_req = actions.propose_change(
        d.billing, "cancel", prior, {"version": prior.version, "evidence": "VD-1"}
    )
    advice(
        d,
        "2",
        rows=[
            row(
                "2",
                claim="CL-2",
                expected="1000",
                gross="1000",
                tax="0",
                net="700",
                adjustment="-300",
                adjustment_type="offset",
                prior_run=prior.ref,
                prior_line=prior_line.token,
            )
        ],
    )
    cancel_req.refresh_from_db()
    assert cancel_req.state == "stale"
    logged = Audit.objects.get(site=d.site, kind="approval.stale")
    assert logged.subject == prior.pk and logged.data["request"] == str(cancel_req.pk)
    # Resolve prior allowance, import clawback to reopen it, then void the clawback.
    allow = Issue.objects.get(site=d.site, line=prior_line, kind="allowance")
    resolve = actions.propose_change(
        d.billing,
        "resolve",
        allow,
        {"version": allow.version, "evidence": "PF-1", "outcome": "explained"},
    )
    actions.decide(d.lead, resolve, "approve")
    clawback_run = advice(
        d,
        "3",
        rows=[
            row(
                "3",
                claim="CL-3",
                expected="1000",
                gross="1000",
                tax="0",
                net="500",
                adjustment="-500",
                adjustment_type="clawback",
                prior_run=prior.ref,
                prior_line=prior_line.token,
            )
        ],
    )
    allow.refresh_from_db()
    assert allow.state == "review"
    void_cb = actions.propose_change(
        d.accounts, "cancel", clawback_run, {"version": clawback_run.version, "evidence": "VD-2"}
    )
    actions.decide(d.lead, void_cb, "approve")
    assert Audit.objects.filter(site=d.site, subject=allow.pk, kind="exception.noted").exists()


def test_voided_line_exposes_expectation_revision_form(desk):
    from desk.services.base import workspace

    from .conftest import signed_in

    with workspace(desk.site, write=True):
        run = advice(desk, "1")
        line = run.lines.get()
        void = actions.propose_change(
            desk.billing, "cancel", run, {"version": run.version, "evidence": "VD-1"}
        )
        actions.decide(desk.lead, void, "approve")
    response = signed_in(desk.billing).get(f"/lines/{line.pk}/")
    assert response.status_code == 200
    assert b"Revise expectation" in response.content
    assert b"Add payer query" not in response.content


def test_unrelated_unapplied_credit_is_summarized_without_staling_close(current):
    from desk.services import reviews

    d = current
    run = advice(d, "1")
    unrelated = credit(d, "900", "99", ref="AD-99")
    cover(d)
    run.refresh_from_db()
    req = actions.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    # The preparer sees the live queue separately. The signed totals are advice-specific.
    from desk.queries import period_queue

    assert not any(x["reference"].startswith("TX-99") for x in req.payload["exceptions"])
    assert req.payload["coverage"]["unallocated"] == 0
    assert req.payload["coverage"]["unallocated_count"] == 0
    context = period_queue(d.site, d.payer, req.payload["coverage"])
    assert context["total"] == 90000 and context["count"] == 1 and context["as_of"]
    issue = Issue.objects.get(site=d.site, credit=unrelated, kind="unapplied")
    reviews.update_issue(
        d.accounts,
        issue,
        {
            "version": issue.version,
            "owner": issue.owner_id,
            "deputy": issue.deputy_id,
            "state": "assigned",
            "action": "verify",
            "next_date": str(issue.next_date),
        },
    )
    actions.decide(d.boss, req, "approve")
    req.refresh_from_db()
    assert req.state == "approved"
