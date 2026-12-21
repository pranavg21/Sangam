from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from desk.models import Issue, Rule
from desk.services import approval, reviews
from desk.services.base import Conflict, Invalid

from .conftest import advice, credit, date_for, match, rule_data


def activate(d, **kwargs):
    r = approval.new_rule(d.billing, rule_data(d, **kwargs))
    approval.decide(d.lead, r, "approve")
    return Rule.objects.get(pk=r.target)


def test_examples_leap_days_month_end_and_holiday(current):
    d = current
    r = activate(d)
    assert reviews.due_at(r, date(2026, 6, 9)) == datetime(
        2026, 6, 24, 17, 30, tzinfo=ZoneInfo("Asia/Kolkata")
    )
    r.inclusive = True
    assert reviews.due_at(r, date(2026, 6, 9)).date() == date(2026, 6, 23)
    r.inclusive = False
    r.days = 1
    r.cutoff = time(0, 0)
    assert reviews.due_at(r, date(2024, 2, 28)).date() == date(2024, 2, 29)
    assert reviews.due_at(r, date(2024, 12, 31)).date() == date(2025, 1, 1)
    r.calendar = "work"
    r.holidays = ["2025-01-06"]
    assert reviews.due_at(r, date(2025, 1, 3)).date() == date(2025, 1, 7)


def test_unknown_and_rule_change(current):
    d = current
    advice(d)
    q = Issue.objects.get(kind="allowance")
    assert reviews.urgency(q)[1] == "Verify today"
    args = {"version": 1, "trigger_date": date_for(), "trigger_proof": "PF-1"}
    with pytest.raises(Conflict):
        reviews.verify_deadline(d.billing, q, args)
    r = activate(d)
    q.refresh_from_db()
    with pytest.raises(Invalid):
        reviews.verify_deadline(
            d.billing, q, dict(args, rule=r.pk, version=q.version, trigger_date=date_for(10))
        )
    reviews.verify_deadline(d.billing, q, dict(args, rule=r.pk, version=q.version))
    assert q.due and q.rule_id == r.id
    activate(d, days="10")
    q.refresh_from_db()
    assert not q.due and not q.trigger_date and q.next_date == timezone.localdate()


def test_split_receipt_requires_finance_and_reversal_rechecks(current):
    d = current
    r = activate(d, trigger="receipt")
    run = advice(d, age=5)
    line = run.lines.get()
    q = Issue.objects.get(line=line, kind="allowance")
    match(d, credit(d, "20000", age=4), line, 2000000)
    effect = match(d, credit(d, "7000", "2", age=2), line, 700000)
    args = {
        "version": q.version,
        "rule": r.pk,
        "trigger_date": date_for(4),
        "trigger_proof": "PF-1",
        "split_confirmed": "yes",
    }
    with pytest.raises(Invalid, match="finance"):
        reviews.verify_deadline(d.billing, q, args)
    reviews.verify_deadline(d.lead, q, args)
    assert q.due
    change = approval.propose_change(d.accounts, "reversal", effect, {"evidence": "PF-2"})
    approval.decide(d.deputy, change, "approve")
    q.refresh_from_db()
    assert q.due is None
    assert reviews.urgency(q)[1] == "Verify today"


def test_ambiguous_agreement_rejected(current):
    d = current
    activate(d)
    req = approval.new_rule(d.billing, rule_data(d, valid_from=date_for(120)))
    with pytest.raises(Invalid, match="overlaps"):
        approval.decide(d.lead, req, "approve")
    assert Rule.objects.filter(approved_at__isnull=False).count() == 1


def test_workflow_evidence_assignment_and_cutoff(current):
    d = current
    activate(d, days="3")
    run = advice(d)
    q = Issue.objects.get(line__run=run, kind="allowance")
    args = {
        "version": q.version,
        "owner": d.billing.pk,
        "deputy": d.deputy.pk,
        "state": "submitted",
        "action": "follow",
        "next_date": date_for(-2),
    }
    with pytest.raises(Invalid, match="today"):
        reviews.update_issue(d.billing, q, args)
    r = reviews.applicable_rules(q).get()
    reviews.verify_deadline(
        d.billing,
        q,
        {"version": q.version, "rule": r.id, "trigger_date": date_for(), "trigger_proof": "PF-1"},
    )
    args["version"] = q.version
    with pytest.raises(Invalid, match="Evidence"):
        reviews.update_issue(d.billing, q, args)
    args["evidence"] = "PF-2"
    with pytest.raises(Invalid, match="cutoff"):
        reviews.update_issue(d.billing, q, dict(args, next_date=date_for(-5)))
    with pytest.raises(Invalid, match="deputy"):
        reviews.update_issue(d.billing, q, dict(args, deputy=d.billing.id))
    reviews.update_issue(d.billing, q, args)
    assert q.state == "submitted"
    with pytest.raises(Conflict):
        reviews.update_issue(d.billing, q, args)


def test_early_cutoff_survives_database_round_trip_in_ist(current):
    d = current
    rule = activate(d, days="2", cutoff="02:30")
    advice(d)
    q = Issue.objects.get(kind="allowance")
    reviews.verify_deadline(
        d.billing,
        q,
        {
            "version": q.version,
            "rule": rule.id,
            "trigger_date": date_for(),
            "trigger_proof": "EV-11",
        },
    )
    q.refresh_from_db()
    assert timezone.localdate(q.due).isoformat() == date_for(-2)
    fields = {
        "version": q.version,
        "owner": d.billing.pk,
        "deputy": d.deputy.pk,
        "state": "assigned",
        "action": "verify",
        "next_date": date_for(-2),
    }
    reviews.update_issue(d.billing, q, fields)
    assert reviews.urgency(q)[0] == 4


def test_closing_open_rule_with_identical_terms_keeps_earlier_deadlines(current):
    d = current
    r1 = activate(d, valid_from=date_for(30))
    advice(d, "1", age=10)
    advice(d, "2", age=1)
    q_keep = Issue.objects.get(kind="allowance", line__run__ref="AD-1")
    q_clear = Issue.objects.get(kind="allowance", line__run__ref="AD-2")
    for q, age in ((q_keep, 10), (q_clear, 1)):
        reviews.verify_deadline(
            d.billing,
            q,
            {
                "version": q.version,
                "rule": r1.pk,
                "trigger_date": date_for(age),
                "trigger_proof": "PF-1",
            },
        )
    # Tighten valid_to to 5 days ago with identical deadline terms.
    activate(d, valid_from=date_for(30), valid_to=date_for(5))
    q_keep.refresh_from_db()
    q_clear.refresh_from_db()
    assert q_keep.due is not None and q_clear.due is None
    from desk.services.assurance import verify

    assert q_keep.rule_id != r1.pk and q_keep.rule.superseded_at is None
    assert verify(d.site)["errors"] == {}


def test_disjoint_earlier_agreement_preserves_current_deadline(current):
    d = current
    present = activate(d, valid_from=date_for(30))
    advice(d)
    issue = Issue.objects.get(kind="allowance")
    reviews.verify_deadline(
        d.billing,
        issue,
        dict(version=issue.version, rule=present.pk, trigger_date=date_for(), trigger_proof="PF-8"),
    )
    previous = (issue.rule_id, issue.due, issue.trigger_proof, issue.version)
    activate(d, valid_from=date_for(120), valid_to=date_for(31), days="10")
    issue.refresh_from_db()
    assert (issue.rule_id, issue.due, issue.trigger_proof, issue.version) == previous
