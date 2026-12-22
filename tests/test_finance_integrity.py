import json
from datetime import datetime, time
from io import BytesIO
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from freezegun import freeze_time
from pypdf import PdfReader

from desk.exports import close_pdf
from desk.models import Close, Issue, Run
from desk.queries import close_evidence, period_queue
from desk.services import approval, assurance, intake, ledger, reviews
from desk.services.base import Invalid, workspace
from tests.conftest import (
    advice,
    cover,
    credit,
    date_for,
    match,
    row,
    rule_data,
    signed_in,
    using_ops,
)


def sign(d, run):
    run.refresh_from_db()
    request = approval.propose_close(d.billing, run, dict(version=run.version, verified="yes"))
    approval.decide(d.boss, request, "approve")
    return Close.objects.get(run=run)


def test_reference_in_unchecked_gap_blocks_close_then_appears_in_handoff(current):
    d = current
    run = advice(d, age=120, rows=[row("1", expected="100", gross="100", tax="0", net="100")])
    match(d, credit(d, "100"), run.lines.get(), 10000)
    other = credit(d, "73", "3", age=55, ref=run.ref)
    cover(d, older=120, newer=120)
    cover(d, older=0, newer=0)
    with pytest.raises(Invalid, match="coverage"):
        close_evidence(d.site, run)
    cover(d, older=55, newer=55)
    record = sign(d, run)
    dates = {date_for(age) for age in (120, 55, 0)}
    assert record.run.status == "exceptions"
    coverage = record.snapshot["coverage"]
    assert {w["start"] for w in coverage["windows"] if w["start"] == w["end"]} == dates
    assert coverage["bank_total"] == 17300 and coverage["unallocated"] == 7300
    pdf = PdfReader(BytesIO(close_pdf(d.boss, record).content))
    output = " ".join(p.extract_text() for p in pdf.pages)
    assert all(v in output for v in dates)
    assert "Only the listed intervals" in output
    assert other.token in output
    assert Issue.objects.filter(credit=other, kind="unapplied").exclude(state="resolved").exists()
    assert other.token in {item["reference"] for item in record.snapshot["exceptions"]}


def test_addition_shows_claim_and_line_proof_after_adjustment_resolution(current):
    d = current
    advice(d, age=2)
    line = row(
        "2",
        claim="CL-1",
        kind="supplement",
        expected="",
        gross="2000",
        tax="0",
        net="2100",
        adjustment="100",
        adjustment_type="addition",
        prior_run="AD-1",
        prior_line="LN-1",
        evidence="ADD-87",
    )
    run = advice(d, "2", rows=[line])
    issue = Issue.objects.get(kind="adjustment")
    fields = dict(evidence="PR-7", version=issue.version, outcome="evidenced")
    request = approval.propose_change(d.accounts, "resolve", issue, fields)
    approval.decide(d.lead, request, "approve")
    cover(d)
    signed = sign(d, run)
    item = signed.snapshot["lines"][0]
    assert item["line_proof"] == "ADD-87" and item["proof"] == "DOC-1"
    assert item["kind"] == "supplement" and item["adjustment_type"] == "addition"
    assert item["prior"] == "AD-1 / LN-1"
    pdf = PdfReader(BytesIO(close_pdf(d.boss, signed).content))
    assert "ADD-87" in " ".join(page.extract_text() for page in pdf.pages)


def test_query_retains_identity_after_reply_and_disallows_duplicate(desk):
    d = desk
    with workspace(d.site, write=True):
        run = advice(d)
        line = run.lines.get()
    client = signed_in(d.billing)

    def submit():
        with workspace(d.site):
            run.refresh_from_db()
        return client.post(
            f"/lines/{line.pk}/query/",
            dict(acting_as=d.billing.pk, operation=uuid4(), version=run.version, evidence="QRY-8"),
        )

    assert submit().status_code == 302
    with workspace(d.site):
        q = Issue.objects.get(kind="query")
    fields = dict(
        acting_as=d.billing.pk,
        operation=uuid4(),
        version=q.version,
        state="submitted",
        next_date=date_for(),
        action="follow",
        owner=q.owner_id,
        deputy=q.deputy_id,
        evidence="RSP-2",
    )
    assert client.post(f"/exceptions/{q.pk}/update/", fields).status_code == 302
    assert submit().status_code == 409
    with workspace(d.site):
        assert Issue.objects.filter(kind="query", line=line).count() == 1
        q.refresh_from_db()
        assert q.opening_reference == "QRY-8" and q.evidence == "RSP-2"
        with pytest.raises(IntegrityError), transaction.atomic():
            Issue.objects.filter(pk=q.pk).update(opening_reference="QRY-9")
        with pytest.raises(IntegrityError), transaction.atomic():
            reviews.create_issue(d.billing, "query", None, line=line, evidence="QRY-8")
        assert assurance.verify(d.site)["errors"] == {}


def test_matching_an_unrelated_entry_does_not_change_the_signed_sheet(current):
    d = current
    first, second = advice(d), advice(d, "2")
    other = credit(d, "27000", "2", ref=second.ref)
    cover(d)
    req = approval.propose_close(d.billing, first, dict(version=first.version, verified="yes"))
    live = period_queue(d.site, d.payer, req.payload["coverage"])
    assert live["total"] == 2700000 and req.payload["coverage"]["unallocated"] == 0
    match(d, other, second.lines.get(), 2700000)
    assert period_queue(d.site, d.payer, req.payload["coverage"])["total"] == 0
    approval.decide(d.boss, req, "approve")
    assert Close.objects.get(run=first).snapshot == req.payload


def test_late_reference_stales_submission_but_another_payer_does_not(current):
    d = current
    first = advice(d)
    cover(d, older=0)
    req = approval.propose_close(d.billing, first, dict(version=first.version, verified="yes"))
    credit(d, "50", "8", age=120, payer=d.second, ref=first.ref)
    assert close_evidence(d.site, first) == req.payload
    credit(d, "50", "9", age=120, ref=first.ref)
    approval.decide(d.boss, req, "approve")
    req.refresh_from_db()
    assert req.state == "stale" and not Close.objects.filter(run=first).exists()


@pytest.mark.parametrize("portion", [0, 2500, 10000])
def test_named_bank_preparer_cannot_review_any_payment_state(current, portion):
    d = current
    run = advice(d, rows=[row(expected="100", gross="100", tax="0", net="100")])
    data = intake.make_preview(
        d.lead,
        "bank",
        dict(count="1", payer=d.payer.pk, source="SRC-91", net="100"),
        [
            dict(
                transaction="TX-91",
                amount="100",
                posted=date_for(),
                value_date=date_for(),
                reference=run.ref,
            )
        ],
    )
    bank = ledger.post(d.lead, data)
    if portion:
        match(d, bank, run.lines.get(), portion)
    cover(d)
    run.refresh_from_db()
    req = approval.propose_close(d.billing, run, dict(version=run.version, verified="yes"))
    assert str(d.lead.user_id) in req.payload["preparers"]
    with pytest.raises(Invalid, match="different finance"):
        approval.decide(d.lead, req, "approve")
    approval.decide(d.boss, req, "approve")
    assert assurance.verify(d.site)["errors"] == {}


@pytest.mark.parametrize("position", ["owner", "deputy"])
@pytest.mark.parametrize("new_role", ["auditor", "inactive"])
def test_reversal_reassigns_closed_work_if_access_changed(current, position, new_role):
    d = current
    run = advice(d)
    line = run.lines.get()
    bank = credit(d)
    match(d, bank, line, 2700000)
    closed = Issue.objects.get(line=line, kind="cash")
    former = getattr(closed, position)
    reviewer = next(x for x in [d.lead, d.deputy, d.boss] if x.pk != former.pk)
    assert closed.state == "resolved"
    approval.change_access(reviewer, former, new_role)
    ledger.reverse(reviewer, line.allocations.get(), "REV-1")
    for issue in Issue.objects.filter(kind__in=["cash", "unapplied"]):
        assert issue.state == "review"
        assert former.pk not in {issue.owner_id, issue.deputy_id}
        assert issue.owner_id != issue.deputy_id
    with using_ops():
        assert assurance.verify(d.site)["errors"] == {}


def supplement(d, **extra):
    fields = dict(kind="supplement", claim="CL-1", expected="", gross="100", tax="0", net="100")
    fields.update(extra)
    later = advice(d, "2", rows=[row("2", **fields)])
    match(d, credit(d, "100", "2"), later.lines.get(), 10000)
    return Issue.objects.get(kind="allowance", line__claim__token="CL-1")


def test_offset_reopens_a_previously_paid_claim(current):
    d = current
    prior = advice(d, age=3, rows=[row(expected="200", gross="100", tax="0", net="100")])
    item = supplement(d)
    req = approval.propose_change(
        d.billing, "resolve", item, dict(version=item.version, evidence="PAID-1", outcome="paid")
    )
    approval.decide(d.lead, req, "approve")
    item.refresh_from_db()
    assert item.outcome == "paid" and item.state == "resolved"
    approval.change_access(d.boss, item.owner, "auditor")
    later = advice(
        d,
        "3",
        actor=d.lead,
        rows=[
            row(
                "3",
                expected="100",
                gross="100",
                net="50",
                tax="0",
                adjustment="-50",
                adjustment_type="offset",
                prior_run=prior.ref,
                prior_line="LN-1",
            )
        ],
    )
    item.refresh_from_db()
    assert not approval.confirmed_payment(item)
    assert item.state == "review" and not item.outcome and item.owner.role != "auditor"
    assert assurance.verify(d.site)["errors"] == {}
    request = approval.propose_change(
        d.accounts, "cancel", later, dict(version=later.version, evidence="VD-2")
    )
    approval.decide(d.boss, request, "approve")
    item.refresh_from_db()
    assert item.state == "review" and item.outcome == ""
    assert approval.confirmed_payment(item)


def test_unrelated_addition_cannot_turn_fully_withheld_supplement_into_recovery(current):
    d = current
    advice(d, age=3, rows=[row(expected="200", gross="100", tax="0", net="100")])
    advice(d, "3", age=4)
    item = supplement(
        d,
        tax="100",
        adjustment="100",
        adjustment_type="addition",
        prior_run="AD-3",
        prior_line="LN-3",
        evidence="ADD-3",
    )
    assert item.amount == 0 and not approval.confirmed_payment(item)
    with pytest.raises(Invalid):
        approval.propose_change(
            d.billing,
            "resolve",
            item,
            dict(version=item.version, evidence="PAID-1", outcome="paid"),
        )


def test_restore_checks_signed_dates_and_other_financial_facts(sites, tmp_path):
    d, b = sites
    reports = []
    with workspace(d.site, write=True):
        run = advice(d, age=2)
        bank = credit(d)
        match(d, bank, run.lines.get(), 2700000)
        cover(d)
        sign(d, run)
        reports.append(assurance.verify(d.site))
    with workspace(b.site, write=True):
        other = credit(b)
        reports.append(assurance.verify(b.site))
    proof = tmp_path / "heads"
    proof.write_text("".join(json.dumps(r) + "\n" for r in reports), encoding="utf-8")
    with using_ops():
        call_command("verify_restore", manifest=str(proof))
    with workspace(b.site, write=True):
        other.source = "DOC-99"
        other.save(update_fields=["source"])
    with using_ops(), pytest.raises(CommandError, match="Financial facts"):
        call_command("verify_restore", manifest=str(proof))
    with workspace(d.site, write=True):
        bank.posted = date_for(1)
        bank.save(update_fields=["posted"])
        assert assurance.verify(d.site)["errors"]["snapshot_evidence"] == 1


def replace_advice(d, original, code, line):
    original.refresh_from_db()
    request = approval.propose_change(
        d.billing, "cancel", original, dict(version=original.version, evidence="VOID-1")
    )
    approval.decide(d.boss, request, "approve")
    return advice(d, code, rows=[line], replaces=original.ref)


def bank_entry_by_lead(d, reference, age):
    data = intake.make_preview(
        d.lead,
        "bank",
        dict(count="1", payer=d.payer.pk, source="SRC-9", net="73"),
        [
            dict(
                transaction="TX-9",
                amount="73",
                posted=date_for(age),
                value_date=date_for(age),
                reference=reference,
            )
        ],
    )
    return ledger.post(d.lead, data)


@pytest.mark.parametrize("replacements", [1, 2])
def test_replaced_advice_reference_stays_in_coverage_and_handoff(current, replacements):
    d = current
    line = row(expected="100", gross="100", tax="0", net="100")
    original = run = advice(d, rows=[line])
    for number in range(replacements):
        run = replace_advice(d, run, str(number + 2), line)
    match(d, credit(d, "100", "2", ref=run.ref), run.lines.get(), 10000)
    cover(d, older=0)
    run.refresh_from_db()
    pending = approval.propose_close(d.billing, run, dict(version=run.version, verified="yes"))

    # A deposit naming the voided original arrives while the close is pending.
    other = bank_entry_by_lead(d, original.ref, 55)
    approval.decide(d.boss, pending, "approve")
    pending.refresh_from_db()
    assert pending.state == "stale" and not Close.objects.filter(run=run).exists()
    with pytest.raises(Invalid, match="coverage"):
        close_evidence(d.site, run)

    cover(d, older=0)
    cover(d, older=55, newer=55)
    run.refresh_from_db()
    request = approval.propose_close(d.billing, run, dict(version=run.version, verified="yes"))
    assert str(d.lead.user_id) in request.payload["preparers"]
    assert request.payload["coverage"]["unallocated"] == 7300
    assert [x["reference"] for x in request.payload["exceptions"]] == [other.token]
    with pytest.raises(Invalid, match="different finance"):
        approval.decide(d.lead, request, "approve")
    approval.decide(d.boss, request, "approve")
    run.refresh_from_db()
    assert run.status == "exceptions"
    signed = Close.objects.get(run=run)
    pdf = PdfReader(BytesIO(close_pdf(d.boss, signed).content))
    output = " ".join(" ".join(page.extract_text() for page in pdf.pages).split())
    assert other.token in output and date_for(55) in output
    assert "2 bank entries / ₹173" in output and "Unallocated for this advice ₹73" in output
    assert assurance.verify(d.site)["errors"] == {}


def test_replaced_advice_reference_is_suggested_on_both_screens(desk):
    d = desk
    line = row(expected="100", gross="100", tax="0", net="100")
    with workspace(d.site, write=True):
        original = advice(d, rows=[line])
        run = replace_advice(d, original, "2", line)
        advice(d, "3")
        bank = credit(d, "100", "9", ref=original.ref)
    client = signed_in(d.accounts)
    page = client.get(f"/settlements/{run.pk}/")
    assert [c.pk for c in page.context["suggestions"]] == [bank.pk]
    page = client.get(f"/bank/{bank.pk}/")
    lines = list(page.context["page"])
    assert lines[0].run_id == run.pk
    assert [entry.linked for entry in lines] == [True, False]


def test_zero_gross_credit_returns_a_paid_claim_to_review(current):
    d = current
    prior = advice(d, age=3, rows=[row(expected="200", gross="100", tax="0", net="100")])
    item = supplement(d)
    request = approval.propose_change(
        d.billing, "resolve", item, dict(version=item.version, evidence="PAID-1", outcome="paid")
    )
    approval.decide(d.lead, request, "approve")
    item.refresh_from_db()
    assert item.outcome == "paid" and item.state == "resolved"
    advice(
        d,
        "3",
        rows=[
            row(
                "3",
                claim="CL-1",
                kind="supplement",
                expected="",
                gross="0",
                tax="0",
                net="50",
                adjustment="50",
                adjustment_type="addition",
                prior_run=prior.ref,
                prior_line="LN-1",
            )
        ],
    )
    item.refresh_from_db()
    assert item.state == "review" and not item.outcome and item.amount == 0
    assert assurance.verify(d.site)["errors"] == {}


def test_passing_a_cutoff_alone_does_not_stale_a_close(current):
    d = current
    today = timezone.localdate()

    def at(hour, minute):
        return datetime.combine(today, time(hour, minute), tzinfo=reviews.IST)

    with freeze_time(at(9, 0)):
        rule = approval.new_rule(d.billing, rule_data(d))
        approval.decide(d.lead, rule, "approve")
        run = advice(d, age=15, rows=[row(), row("2")])
        item = Issue.objects.get(kind="allowance", line__claim__token="CL-1")
        reviews.verify_deadline(
            d.billing,
            item,
            dict(
                version=item.version,
                rule=rule.target,
                trigger_date=date_for(15),
                trigger_proof="PF-1",
            ),
        )
        assert item.due == at(17, 30)
        cover(d)
        run.refresh_from_db()
        request = approval.propose_close(d.billing, run, dict(version=run.version, verified="yes"))
    with freeze_time(at(17, 31)):
        approval.decide(d.boss, request, "approve")
    request.refresh_from_db()
    assert request.state == "approved"
    assert Close.objects.get(run=run).snapshot == request.payload


def test_reopened_allowance_reopens_every_advice_on_the_claim(desk):
    d = desk
    with workspace(d.site, write=True):
        prior = advice(d, age=3, rows=[row(expected="200", gross="100", tax="0", net="100")])
        item = supplement(d)
        later = Run.objects.get(ref="AD-2")
        request = approval.propose_change(
            d.billing,
            "resolve",
            item,
            dict(version=item.version, evidence="PAID-1", outcome="paid"),
        )
        approval.decide(d.lead, request, "approve")
        cover(d)
        assert sign(d, later).snapshot["exceptions"] == []
        item.refresh_from_db()
    response = signed_in(d.lead).post(
        f"/exceptions/{item.pk}/update/",
        dict(
            operation=str(uuid4()),
            acting_as=str(d.lead.pk),
            version=item.version,
            state="review",
            owner=str(item.owner_id),
            deputy=str(item.deputy_id),
            action="verify",
            next_date=date_for(),
            evidence="PF-3",
        ),
    )
    assert response.status_code == 302
    with workspace(d.site):
        later.refresh_from_db()
        prior.refresh_from_db()
        assert later.status == prior.status == "review"
        assert assurance.verify(d.site)["errors"] == {}
