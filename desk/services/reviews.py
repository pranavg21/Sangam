"""Separate uncertainty, verified contractual time and internal follow-up."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Case, Count, F, Q, Sum, Value, When
from django.db.models.functions import Abs, Coalesce
from django.utils import timezone

from desk.models import Allocation, Issue, Rule
from desk.services.base import (
    ACCOUNTS,
    BILLING,
    FINANCE,
    Conflict,
    Invalid,
    audit,
    audit_many,
    available_owners,
    current,
    eligible_owners,
    require,
    select_owners,
)
from desk.services.intake import as_uuid, choice, day, token

IST = ZoneInfo("Asia/Kolkata")
K = Issue.Kind
S = Issue.State
ACTIONS = {
    "verify": "Verify evidence",
    "allocate": "Find bank allocation",
    "collect": "Confirm receipt",
    "tariff": "Check tariff",
    "request": "Request clarification",
    "follow": "Follow up with payer",
    "tax": "Check withholding",
    "escalate": "Escalate to finance",
    "file": "Prepare response",
    "monitor": "Monitor next run",
    "closed": "No further action",
}
OUTCOMES = {
    "explained": "Valid difference",
    "denied": "Denial accepted",
    "paid": "Confirmed receipt",
    "corrected": "Corrected basis",
    "evidenced": "Evidence verified",
    "withdrawn": "Query withdrawn",
}
TRANSITIONS = {
    S.REVIEW: {S.ASSIGNED, S.SUBMITTED, S.WAITING},
    S.ASSIGNED: {S.ASSIGNED, S.SUBMITTED, S.WAITING},
    S.SUBMITTED: {S.SUBMITTED, S.ANSWERED, S.WAITING},
    S.ANSWERED: {S.ASSIGNED, S.SUBMITTED, S.ANSWERED, S.WAITING},
    S.WAITING: {S.WAITING, S.ANSWERED, S.ASSIGNED, S.SUBMITTED},
    S.RESOLVED: {S.REVIEW},
}


def due_at(rule, event):
    if not rule.approved_at or rule.maker_id == rule.approver_id:
        raise Invalid("Only independently approved rules can calculate a deadline.")
    remaining = rule.days
    cursor = event if rule.inclusive else event + timedelta(days=1)
    holidays = set(rule.holidays)
    while remaining:
        if rule.calendar == Rule.Calendar.ALL or (
            cursor.weekday() < 5 and cursor.isoformat() not in holidays
        ):
            remaining -= 1
        if remaining:
            cursor += timedelta(days=1)
    return datetime.combine(cursor, rule.cutoff, tzinfo=IST)


def dates_for(issue, trigger):
    if trigger == "decision":
        return {issue.line.run.decision}
    if trigger == "advice":
        return {issue.line.run.received}
    if trigger == "receipt":
        return {
            a.credit.posted
            for a in Allocation.objects.filter(
                site_id=issue.site_id,
                line=issue.line,
                reverses__isnull=True,
                reversal__isnull=True,
                credit__voided=False,
                amount__gt=0,
            ).select_related("credit")
        }
    return set()


def applicable_rules(issue):
    if not issue.line_id:
        return Rule.objects.none()
    date = issue.line.run.decision
    return Rule.objects.filter(
        site_id=issue.site_id,
        payer=issue.payer,
        scope=issue.kind,
        approved_at__isnull=False,
        superseded_at__isnull=True,
        valid_from__lte=date,
    ).filter(Q(valid_to__isnull=True) | Q(valid_to__gte=date))


def verify_deadline(actor, issue, fields):
    require(actor, BILLING)
    current(issue, fields.get("version", 0))
    if not issue.needs_rule or issue.state == S.RESOLVED:
        raise Invalid("This item has no open contractual deadline.")
    rules = list(applicable_rules(issue))
    if len(rules) != 1 or rules[0].pk != as_uuid(fields.get("rule")):
        raise Conflict(
            "The applicable rule is missing or ambiguous. Ask finance to verify it today."
        )
    rule = rules[0]
    event = day(fields.get("trigger_date"), "trigger date")
    evidence = token(fields.get("trigger_proof"), "trigger proof")
    possible = dates_for(issue, rule.trigger)
    if rule.trigger != "query":
        if not possible or event not in possible:
            raise Invalid("The date must match supported source evidence.")
        if len(possible) > 1 and (fields.get("split_confirmed") != "yes" or actor.role != FINANCE):
            raise Invalid(
                "A finance lead must confirm the governing date when there are split receipts."
            )
    due = due_at(rule, event)
    prior = issue.due
    if prior and due > prior and actor.role != FINANCE:
        raise Invalid("Only finance may verify a later cutoff. Preserve the existing evidence.")
    issue.rule = rule
    issue.trigger_date = event
    issue.trigger_proof = evidence
    issue.due = due
    issue.confirmed_by = actor
    issue.next_date = min(
        issue.next_date, max(timezone.localdate(), due.date() - timedelta(days=1))
    )
    issue.version += 1
    issue.save()
    audit(
        actor,
        "deadline.verified",
        issue,
        "Verified the governing event and cutoff.",
        {
            "from": prior.isoformat() if prior else None,
            "due": due.isoformat(),
            "event": event.isoformat(),
            "rule": str(rule.id),
            "version": rule.version,
            "proof": evidence,
        },
    )


def clear_deadline(actor, issue, reason):
    if not issue.needs_rule or issue.state == S.RESOLVED:
        return
    old = issue.due
    issue.due = None
    issue.rule = None
    issue.trigger_date = None
    issue.trigger_proof = ""
    issue.confirmed_by = None
    issue.next_date = timezone.localdate()
    issue.version += 1
    issue.save()
    if old:
        audit_many(
            issue.site_id,
            actor,
            [("deadline.invalidated", issue, reason, {"previous": old.isoformat()})],
        )


def create_issue(
    actor,
    kind,
    amount,
    *,
    line=None,
    credit=None,
    action="verify",
    evidence="",
    owners=None,
    batch=None,
):
    owner, deputy = owners or available_owners(
        actor, banking=kind in (K.CASH, K.UNAPPLIED, K.TAX, K.ADJUSTMENT)
    )
    issue = Issue(
        site=actor.site,
        kind=kind,
        amount=amount,
        owner=owner,
        deputy=deputy,
        line=line,
        credit=credit,
        action=action,
        opening_reference=evidence if kind == K.QUERY else "",
        evidence=evidence,
        next_date=timezone.localdate(),
    )
    if batch is not None:
        batch.append(issue)
    else:
        post_issues(actor, [issue])
    return issue


def post_issues(actor, batch):
    if not batch:
        return
    Issue.objects.bulk_create(batch, batch_size=300)
    audit_many(
        actor.site_id,
        actor,
        [
            (
                "exception.opened",
                item,
                f"{item.get_kind_display()} opened.",
                {
                    "amount": item.amount,
                    "owner": str(item.owner_id),
                    "deputy": str(item.deputy_id),
                    "line": str(item.line_id) if item.line_id else None,
                    "credit": str(item.credit_id) if item.credit_id else None,
                    **(
                        {"opening_reference": item.opening_reference}
                        if item.kind == K.QUERY
                        else {}
                    ),
                },
            )
            for item in batch
        ],
    )


def ensure_handoff(actor, issue, owners=None):
    # Access changes transfer open work only. A resolved item can outlive either assignee.
    previous = [issue.owner_id, issue.deputy_id]
    valid = eligible_owners(issue.site_id).in_bulk(previous)
    if len(valid) == 2:
        return False
    candidates = owners or select_owners(issue.site_id, banking=issue.kind in (K.CASH, K.UNAPPLIED))
    issue.owner = valid.get(issue.owner_id) or valid.get(issue.deputy_id) or candidates[0]
    issue.deputy = next(m for m in candidates if m.pk != issue.owner_id)
    audit_many(
        issue.site_id,
        actor,
        [
            (
                "exception.handoff",
                issue,
                "Restored permanent coverage for an open item.",
                {
                    "owner": str(issue.owner_id),
                    "deputy": str(issue.deputy_id),
                    "previous": [str(member) for member in previous],
                },
            )
        ],
    )
    return True


def sync_balance(actor, kind, amount, *, line=None, credit=None, owners=None):
    """Bank questions resolve only from the ledger, never by a status button."""
    issue = Issue.objects.filter(site=actor.site, kind=kind, line=line, credit=credit).first()
    if not issue:
        if amount:
            return create_issue(
                actor, kind, amount, line=line, credit=credit, action="allocate", owners=owners
            )
        return None
    if issue.amount == amount and (issue.state == S.RESOLVED) == (amount == 0):
        return issue
    issue.amount = amount
    if amount == 0:
        issue.state = S.RESOLVED
        issue.action = "closed"
        issue.outcome = "balanced"
    elif issue.state == S.RESOLVED:
        ensure_handoff(actor, issue, owners)
        issue.state = S.REVIEW
        issue.action = "allocate"
        issue.outcome = ""
        issue.next_date = timezone.localdate()
    issue.version += 1
    issue.save()
    audit(
        actor,
        "exception.balance",
        issue,
        "Recomputed remaining cash from confirmed allocations.",
        {"remaining": amount, "state": issue.state},
    )
    return issue


def refresh_allowance(actor, claim, *, reason="Expectation changed.", force=False, owners=None):
    active = claim.lines.exclude(run__status="void")
    initial = active.filter(kind="initial").first()
    if not initial:
        return
    gross = active.aggregate(n=Sum("gross"))["n"] or 0
    gap = None if claim.expected is None else claim.expected - gross
    issue = Issue.objects.filter(site=actor.site, kind=K.ALLOWANCE, line=initial).first()
    if not issue:
        if gap is None or gap or force:
            return create_issue(
                actor, K.ALLOWANCE, gap, line=initial, action="tariff", owners=owners
            )
        return
    if gap != issue.amount or force:
        if issue.state == S.RESOLVED:
            ensure_handoff(actor, issue, owners)
        old = issue.amount
        issue.amount = gap
        issue.state = S.REVIEW
        issue.outcome = ""
        issue.action = "verify"
        issue.next_date = timezone.localdate()
        issue.version += 1
        issue.save()
        audit(actor, "exception.reassess", issue, reason, {"previous": old, "difference": gap})
        clear_deadline(actor, issue, "Recheck the trigger after a source change.")
    return issue


def update_issue(actor, issue, fields):
    require(actor, ACCOUNTS, BILLING)
    current(issue, fields.get("version", 0))
    if actor.role != FINANCE and actor.pk not in {issue.owner_id, issue.deputy_id}:
        raise Invalid("Only the assigned team, deputy or finance may change this item.")
    state = choice(fields.get("state"), TRANSITIONS[issue.state], "next state")
    if issue.kind in [K.UNAPPLIED, K.CASH] and (state == S.REVIEW or state == S.RESOLVED):
        raise Invalid("Cash items follow the allocation record.")
    owner = as_uuid(fields.get("owner"))
    deputy = as_uuid(fields.get("deputy"))
    valid = eligible_owners(actor.site_id).filter(pk__in=[owner, deputy])
    if owner == deputy or valid.count() != 2:
        raise Invalid("Select a different active owner and deputy.")
    action = choice(fields.get("action"), set(ACTIONS) - {"closed"}, "next action")
    next_date = day(fields.get("next_date"), "next review", future=True)
    if next_date < timezone.localdate():
        raise Invalid("Select today or a future date for the next review.")
    if (
        issue.needs_rule
        and (not issue.due or timezone.localdate(issue.due, IST) <= timezone.localdate())
        and next_date != timezone.localdate()
    ):
        raise Invalid("Verify an unknown or expired deadline today.")
    if issue.due and next_date > max(timezone.localdate(issue.due, IST), timezone.localdate()):
        raise Invalid("The next action cannot be after the confirmed cutoff.")
    proof = token(
        fields.get("evidence", ""),
        optional=state not in (S.SUBMITTED, S.ANSWERED, S.WAITING, S.REVIEW),
    )
    if issue.state == S.RESOLVED:
        issue.outcome = ""
    issue.evidence = proof or issue.evidence
    issue.owner_id, issue.deputy_id, issue.action, issue.state, issue.next_date = (
        owner,
        deputy,
        action,
        state,
        next_date,
    )
    issue.version += 1
    issue.save()
    if state == S.REVIEW:
        clear_deadline(actor, issue, "Reopened for a fresh check.")
    audit(
        actor,
        "exception.updated",
        issue,
        issue.get_state_display() + " · " + ACTIONS[action],
        {
            "owner": str(owner),
            "deputy": str(deputy),
            "action": action,
            "evidence": proof,
            "next": next_date.isoformat(),
        },
    )


def urgency(issue, today=None):
    today = today or timezone.localdate()
    if issue.state == S.RESOLVED:
        return 5, "Resolved", "green"
    if issue.needs_rule and not issue.due:
        return 0, "Verify today", "red"
    if issue.due and issue.due <= timezone.now():
        return 0, "Cutoff passed", "red"
    limit = min(
        issue.next_date, timezone.localdate(issue.due, IST) if issue.due else issue.next_date
    )
    if limit < today:
        return 1, "Overdue", "red"
    if limit == today:
        return 2, "Today", "amber"
    if limit == today + timedelta(days=1):
        return 3, "Tomorrow", "amber"
    return 4, limit.strftime("%d %b"), "muted"


def review_rows(site, *, open_only=True):
    qs = Issue.objects.filter(site=site).select_related(
        "owner__user",
        "deputy__user",
        "line__run__payer",
        "line__claim",
        "credit__payer",
        "credit__entered_by",
        "rule",
        "confirmed_by__user",
    )
    if open_only:
        qs = qs.exclude(state=S.RESOLVED)
    return qs


def rank_reviews(source):
    """Apply the same ordering as urgency() in SQL so paging never loads the whole queue."""
    now = timezone.now()
    today = timezone.localdate(now, IST)
    tomorrow = today + timedelta(days=1)
    next_day = datetime.combine(tomorrow, datetime.min.time(), tzinfo=IST)
    priority = Case(
        When(state=S.RESOLVED, then=Value(5)),
        When(Q(kind__in=(K.ALLOWANCE, K.QUERY), due__isnull=True) | Q(due__lte=now), then=Value(0)),
        When(next_date__lt=today, then=Value(1)),
        When(Q(next_date=today) | Q(due__lt=next_day), then=Value(2)),
        When(Q(next_date=tomorrow) | Q(due__lt=next_day + timedelta(days=1)), then=Value(3)),
        default=Value(4),
    )
    return source.annotate(sort_order=priority).order_by(
        "sort_order",
        "next_date",
        F("due").asc(nulls_last=True),
        Coalesce(Abs("amount"), Value(0, output_field=Issue._meta.get_field("amount"))).desc(),
        "pk",
    )


def card_reviews(source, limit):
    """Rank IDs before joining people and case labels for the short dashboard and run lists."""
    ranked_ids = rank_reviews(source).values("pk")[:limit]
    cards = (
        source.select_related(None)
        .filter(pk__in=ranked_ids)
        .select_related("owner__user", "line__claim", "credit")
        .only(
            "id",
            "kind",
            "state",
            "due",
            "next_date",
            "action",
            "amount",
            "credit__token",
            "line__claim__token",
            "owner__user__first_name",
            "owner__user__last_name",
            "owner__user__username",
        )
        .order_by()
    )
    return prioritize(cards)


def first_reviews(source, limit):
    ranked = rank_reviews(source)
    counts = ranked.aggregate(total=Count("pk"), urgent=Count("pk", filter=Q(sort_order__lt=2)))
    return card_reviews(source, limit), counts["total"], counts["urgent"]


def prioritize(issues):
    result = list(issues)
    today = timezone.localdate()
    for obj in result:
        obj.priority, obj.urgency, obj.tone = urgency(obj, today)
        obj.next_action = ACTIONS.get(obj.action, "Review")
    return sorted(
        result,
        key=lambda obj: (
            obj.priority,
            obj.next_date,
            obj.due or datetime(2101, 1, 1, tzinfo=IST),
            -abs(obj.amount or 0),
            str(obj.pk),
        ),
    )
