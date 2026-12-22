"""Shared read models for screens, approved snapshots and reports."""

from datetime import timedelta

from django.db import connection
from django.db.models import (
    BigIntegerField,
    Count,
    F,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Abs, Coalesce
from django.utils import timezone

from desk.models import Allocation, Credit, Issue, Line, Run
from desk.services.base import Invalid, eligible_owners
from desk.services.ledger import coverage_windows, named_refs
from desk.services.reviews import ACTIONS, review_rows

CASH_KINDS = (Issue.Kind.CASH, Issue.Kind.UNAPPLIED)
CLOSED = (Run.Status.CLOSED, Run.Status.EXCEPTIONS)
RUN_TONE = {
    "closed": "green",
    "exceptions": "amber",
    "review": "blue",
    "ready": "violet",
    "void": "muted",
}


def line_data(site):
    return (
        Line.objects.filter(site=site)
        .select_related("claim", "prior__run")
        .prefetch_related(
            Prefetch(
                "allocations",
                queryset=Allocation.objects.select_related(
                    "credit__entered_by", "maker__user", "reverses", "reversal"
                ).order_by("created"),
                to_attr="movements",
            )
        )
    )


def linked_total(site, ids):
    return dict(
        Line.objects.filter(site=site, claim_id__in=ids)
        .exclude(run__status="void")
        .order_by()
        .values_list("claim_id")
        .annotate(total=Sum("gross"))
    )


def runs(site):
    return (
        Run.objects.filter(site=site)
        .select_related("payer", "entered_by__user")
        .prefetch_related(
            Prefetch("lines", queryset=line_data(site), to_attr="items"),
        )
    )


def summarize_many(site, qs):
    data = list(qs)
    totals = linked_total(site, [line.claim_id for run in data for line in run.items])
    for run in data:
        summarize(run, totals)
    return data


def summarize(run, totals):
    run.expected = 0
    run.unknown = 0
    run.tax = run.adjustments = run.received_cash = run.difference = run.balance = run.open_cash = 0
    run.matched = run.partial = 0
    run.tone = RUN_TONE[run.status]
    for entry in run.items:
        entry.paid = sum(a.amount for a in entry.movements)
        entry.remaining = entry.net - entry.paid
        entry.gap = (
            None
            if entry.claim.expected is None
            else entry.claim.expected - totals.get(entry.claim_id, 0)
        )
        entry.active_allocations = [
            a for a in entry.movements if not a.reverses_id and not hasattr(a, "reversal")
        ]
        if entry.kind == "initial":
            if entry.gap is None:
                run.unknown += 1
            else:
                run.difference += max(entry.gap, 0)
                run.expected += entry.claim.expected
        run.received_cash += entry.paid
        run.tax += entry.tax
        run.adjustments += entry.adjustment
        run.matched += int(not entry.remaining)
        run.partial += int(bool(entry.paid and entry.remaining))
        run.open_cash += abs(entry.remaining)
    run.balance = run.net_control - run.received_cash
    run.percent = round(run.matched * 100 / run.line_count)
    run.unmatched = run.line_count - run.partial - run.matched
    return run


def cash_summaries(site, qs):
    """List pages only need the cash fact per line. Keep full evidence joins for the detail view."""
    records = list(qs)
    index = {run.id: run for run in records}
    for run in records:
        run.tone = RUN_TONE[run.status]
        run.open_cash = run.received_cash = run.matched = run.partial = run.unmatched = 0
    entries = (
        Line.objects.filter(site=site, run_id__in=index)
        .order_by()
        .values("id", "run_id", "net")
        .annotate(paid=Sum("allocations__amount", default=0))
        .values_list("run_id", "net", "paid")
    )
    for run_id, net, paid in entries:
        run = index[run_id]
        run.received_cash += paid
        run.open_cash += abs(net - paid)
        if paid == net:
            run.matched += 1
        elif paid:
            run.partial += 1
        else:
            run.unmatched += 1
    return records


def run_summary(site, id):
    run = runs(site).get(pk=id)
    return summarize(run, linked_total(site, [line.claim_id for line in run.items]))


def line_paid_expr(site):
    paid = (
        Allocation.objects.filter(site=site, line_id=OuterRef("pk"))
        .order_by()
        .values("line_id")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    zero = Value(0, output_field=BigIntegerField())
    return Coalesce(
        Subquery(paid, output_field=BigIntegerField()), zero, output_field=BigIntegerField()
    )


def credit_applied_expr(site):
    applied = (
        Allocation.objects.filter(site=site, credit_id=OuterRef("pk"))
        .order_by()
        .values("credit_id")
        .annotate(total=Sum("amount"))
        .values("total")
    )
    zero = Value(0, output_field=BigIntegerField())
    return Coalesce(
        Subquery(applied, output_field=BigIntegerField()), zero, output_field=BigIntegerField()
    )


def bank_entries(site):
    return (
        Credit.objects.filter(site=site)
        .select_related("payer", "entered_by__user")
        .annotate(applied=credit_applied_expr(site))
    )


def bank_state(credit):
    credit.remaining = credit.amount - credit.applied
    if credit.voided:
        credit.match, credit.tone = "Voided", "muted"
    elif not credit.remaining:
        credit.match, credit.tone = "Matched", "green"
    elif credit.applied:
        credit.match, credit.tone = "Partial", "blue"
    else:
        credit.match, credit.tone = "Unmatched", "amber"
    return credit


def period_queue(site, payer, coverage):
    """Live payer context for the preparer, separate from advice-level sign-off."""
    scope = Q()
    for check in coverage.get("windows") or [coverage]:
        scope |= Q(credit__posted__range=(check["start"], check["end"]))
    summary = (
        Issue.objects.filter(scope, site=site, kind="unapplied", credit__payer=payer)
        .exclude(state="resolved")
        .aggregate(
            total=Coalesce(Sum(Abs(F("amount"))), Value(0, output_field=BigIntegerField())),
            count=Count("pk"),
        )
    )
    return {**summary, "as_of": timezone.now()}


def close_evidence(site, run):
    run = run_summary(site, run.pk)
    windows = coverage_windows(run)
    if not windows:
        raise Invalid(
            "Verify coverage for the advice, linked deposits and open bank entries naming this advice or one it replaced."
        )
    if run.status in (*CLOSED, "void"):
        raise Invalid("This run is already signed off or voided.")
    if (
        len(run.items) != run.line_count
        or sum(entry.net for entry in run.items) != run.net_control
        or sum(entry.gross for entry in run.items) != run.gross_control
    ):
        raise Invalid("Source controls do not balance. Notify the finance lead.")
    linked_credits = list(
        Allocation.objects.filter(
            site=site, line__run=run, reverses__isnull=True, reversal__isnull=True
        ).values_list("credit_id", flat=True)
    )
    run_unapplied = Q(credit__reference__in=named_refs(run))
    if linked_credits:
        run_unapplied |= Q(credit_id__in=linked_credits)
    open_items = review_rows(site).filter(
        Q(line__run=run)
        | Q(line__claim_id__in=[i.claim_id for i in run.items], kind="allowance")
        | (Q(kind="unapplied", credit__payer=run.payer) & run_unapplied)
    )
    # The digest covers this order. Use recorded facts only, never urgency, which moves with time.
    items = sorted(
        open_items,
        key=lambda x: (
            x.next_date,
            x.due is None,
            x.due.timestamp() if x.due else 0,
            -abs(x.amount or 0),
            str(x.pk),
        ),
    )
    owners = set(eligible_owners(site.pk).values_list("pk", flat=True))
    valid_owners = all(
        x.owner_id != x.deputy_id and x.owner_id in owners and x.deputy_id in owners for x in items
    )
    if not valid_owners:
        raise Invalid("Assign each open item to an active owner and deputy.")
    lines = []
    people = {str(run.entered_by.user_id), *(str(w.verifier.user_id) for w in windows)}
    named_bank = [x for x in items if x.kind == Issue.Kind.UNAPPLIED]
    people.update(str(x.credit.entered_by.user_id) for x in named_bank)
    for entry in run.items:
        if entry.remaining and not any(i.line_id == entry.pk and i.kind == "cash" for i in items):
            raise Invalid("Unassigned cash difference. Ask finance to review.")
        if (
            entry.kind == "initial"
            and entry.claim.expected is None
            and not any(i.line_id == entry.pk and i.kind == "allowance" for i in items)
        ):
            raise Invalid("Unverified payer expectation. Reopen the allowance review.")
        links = []
        for a in entry.active_allocations:
            people.update((str(a.maker.user_id), str(a.credit.entered_by.user_id)))
            links.append(
                {
                    "id": str(a.pk),
                    "entry": a.credit.token,
                    "date": a.credit.posted.isoformat(),
                    "amount": a.amount,
                    "evidence": a.evidence,
                    "maker": a.maker.name,
                }
            )
        lines.append(
            {
                "token": entry.token,
                "kind": entry.kind,
                "line_proof": entry.evidence,
                "adjustment_type": entry.adjustment_type,
                "case": entry.claim.token,
                "revision": entry.claim.version,
                "expected": entry.claim.expected if entry.kind == "initial" else None,
                "basis": entry.claim.basis,
                "proof": entry.claim.evidence,
                "gross": entry.gross,
                "tax": entry.tax,
                "adjustment": entry.adjustment,
                "prior": f"{entry.prior.run.ref} / {entry.prior.token}" if entry.prior_id else "",
                "net": entry.net,
                "matched": entry.paid,
                "outstanding": entry.remaining,
                "links": links,
            }
        )
    outstanding = [
        {
            "id": str(x.pk),
            "version": x.version,
            "kind": x.get_kind_display(),
            "reference": x.reference,
            "opening_reference": x.opening_reference,
            "advice": x.line.run.ref if x.line_id else "",
            "line": x.line.token if x.line_id else "",
            "posted": x.credit.posted.isoformat() if x.credit_id else None,
            "state": x.get_state_display(),
            "amount": x.amount,
            "owner": x.owner.name,
            "deputy": x.deputy.name,
            "action": ACTIONS.get(x.action, "Review"),
            "next": x.next_date.isoformat(),
            "due": timezone.localtime(x.due).isoformat() if x.due else None,
            "evidence": x.evidence,
            "rule": str(x.rule_id) if x.rule_id else None,
            "verification_required": x.needs_rule and not x.due,
            "terms": (
                {
                    "alias": x.rule.alias,
                    "version": x.rule.version,
                    "clause": x.rule.clause,
                    "source": x.rule.evidence,
                    "trigger": x.rule.get_trigger_display(),
                    "event": x.trigger_date.isoformat(),
                    "proof": x.trigger_proof,
                    "confirmed": x.confirmed_by.name,
                    "channel": x.rule.channel,
                    "receipt": x.rule.receipt_required,
                }
                if x.due
                else None
            ),
        }
        for x in items
    ]
    unallocated = sum(abs(x.amount) for x in named_bank)
    unallocated_count = len(named_bank)
    if len(windows) == 1:
        control = windows[0]
        coverage_data = {
            "id": str(control.pk),
            "start": control.start.isoformat(),
            "end": control.end.isoformat(),
            "proof": control.evidence,
            "unallocated": unallocated,
            "unallocated_count": unallocated_count,
            "verified_by": control.verifier.name,
            "bank_count": control.credit_count,
            "bank_total": control.cash_total,
            "line_count": control.line_count,
            "advice_total": control.advice_total,
        }
    else:
        advice_scope = Q()
        bank_scope = Q()
        for window in windows:
            advice_scope |= Q(received__range=(window.start, window.end))
            bank_scope |= Q(posted__range=(window.start, window.end))
        covered_runs = list(
            Run.objects.filter(advice_scope, site=site, payer=run.payer)
            .exclude(status=Run.Status.VOID)
            .values_list("line_count", "net_control")
        )
        covered_credits = list(
            Credit.objects.filter(bank_scope, site=site, payer=run.payer, voided=False).values_list(
                "amount", flat=True
            )
        )
        coverage_data = {
            "id": str(windows[0].pk),
            "start": min(w.start for w in windows).isoformat(),
            "end": max(w.end for w in windows).isoformat(),
            "proof": ", ".join(w.evidence for w in windows),
            "unallocated": unallocated,
            "unallocated_count": unallocated_count,
            "verified_by": ", ".join(dict.fromkeys(w.verifier.name for w in windows)),
            "bank_count": len(covered_credits),
            "bank_total": sum(covered_credits),
            "line_count": sum(r[0] for r in covered_runs),
            "advice_total": sum(r[1] for r in covered_runs),
            "windows": [
                {
                    "id": str(w.pk),
                    "start": w.start.isoformat(),
                    "end": w.end.isoformat(),
                    "proof": w.evidence,
                    "verified_by": w.verifier.name,
                    "bank_count": w.credit_count,
                    "bank_total": w.cash_total,
                    "line_count": w.line_count,
                    "advice_total": w.advice_total,
                }
                for w in windows
            ],
        }
    return {
        "schema": 2,
        "site_id": str(site.pk),
        "payer_code": run.payer.code,
        "advice": run.ref,
        "payer": run.payer.name,
        "account": site.account,
        "site": site.name,
        "entered": run.received.isoformat(),
        "decision": run.decision.isoformat(),
        "evidence": run.source,
        "revision": run.version,
        "gross": run.gross_control,
        "tax": run.tax,
        "adjustment": run.adjustments,
        "net": run.net_control,
        "cash": run.received_cash,
        "outstanding": run.open_cash,
        "partial": run.partial,
        "allowance_gap": run.difference,
        "unknown": run.unknown,
        "lines": lines,
        "exceptions": outstanding,
        "preparers": sorted(people),
        "coverage": coverage_data,
    }


def period_figures(site, start, end, payer=None):
    """Single-pass CTE aggregates shared by Overview and Reports without correlated SubPlans."""
    line_payer_sql = " AND r.payer_id = %s" if payer else ""
    line_payer_args = [payer.pk] if payer else []
    credit_payer_sql = " AND cr.payer_id = %s" if payer else ""
    credit_payer_args = [payer.pk] if payer else []
    with connection.cursor() as cur:
        cur.execute(
            f"""
            WITH scoped_lines AS (
                SELECT l.id, l.claim_id, l.kind, l.net, c.expected
                FROM desk_line l
                JOIN desk_run r ON r.id = l.run_id AND r.site_id = l.site_id
                JOIN desk_claim c ON c.id = l.claim_id AND c.site_id = l.site_id
                WHERE l.site_id = %s
                  AND r.status <> 'void'
                  AND r.received BETWEEN %s AND %s{line_payer_sql}
            ),
            line_paid AS (
                SELECT a.line_id, SUM(a.amount) AS paid
                FROM desk_allocation a
                WHERE a.site_id = %s
                  AND a.line_id IN (SELECT id FROM scoped_lines)
                GROUP BY a.line_id
            ),
            claim_gross AS (
                SELECT l.claim_id, SUM(l.gross) AS gross
                FROM desk_line l
                JOIN desk_run r ON r.id = l.run_id AND r.site_id = l.site_id
                WHERE l.site_id = %s
                  AND r.status <> 'void'
                  AND l.claim_id IN (SELECT claim_id FROM scoped_lines WHERE kind = 'initial')
                GROUP BY l.claim_id
            )
            SELECT
                COALESCE(SUM(COALESCE(lp.paid, 0)), 0),
                COALESCE(SUM(ABS(sl.net - COALESCE(lp.paid, 0))), 0),
                COUNT(*) FILTER (WHERE COALESCE(lp.paid, 0) = sl.net),
                COUNT(*) FILTER (WHERE COALESCE(lp.paid, 0) <> sl.net AND COALESCE(lp.paid, 0) <> 0),
                COUNT(*) FILTER (WHERE COALESCE(lp.paid, 0) <> sl.net AND COALESCE(lp.paid, 0) = 0),
                COUNT(*) FILTER (WHERE sl.kind = 'initial' AND sl.expected IS NULL),
                COALESCE(SUM(
                    CASE WHEN sl.kind = 'initial' AND sl.expected IS NOT NULL
                         THEN GREATEST(sl.expected - COALESCE(cg.gross, 0), 0)
                         ELSE 0 END
                ), 0)
            FROM scoped_lines sl
            LEFT JOIN line_paid lp ON lp.line_id = sl.id
            LEFT JOIN claim_gross cg ON cg.claim_id = sl.claim_id
            """,
            [site.pk, start, end, *line_payer_args, site.pk, site.pk],
        )
        matched, outstanding, matched_c, partial_c, unmatched_c, unknown, short = (
            int(v) for v in cur.fetchone()
        )
        cur.execute(
            f"""
            WITH scoped_credits AS (
                SELECT cr.id, cr.amount
                FROM desk_credit cr
                WHERE cr.site_id = %s
                  AND cr.voided = FALSE
                  AND cr.posted BETWEEN %s AND %s{credit_payer_sql}
            ),
            credit_applied AS (
                SELECT a.credit_id, SUM(a.amount) AS applied
                FROM desk_allocation a
                WHERE a.site_id = %s
                  AND a.credit_id IN (SELECT id FROM scoped_credits)
                GROUP BY a.credit_id
            )
            SELECT
                COALESCE(SUM(ABS(sc.amount - COALESCE(ca.applied, 0))), 0),
                COUNT(*) FILTER (WHERE sc.amount <> COALESCE(ca.applied, 0))
            FROM scoped_credits sc
            LEFT JOIN credit_applied ca ON ca.credit_id = sc.id
            """,
            [site.pk, start, end, *credit_payer_args, site.pk],
        )
        unallocated, unallocated_count = (int(v) for v in cur.fetchone())
    return {
        "matched": matched,
        "outstanding": outstanding,
        "matched_count": matched_c,
        "partial_count": partial_c,
        "unmatched_count": unmatched_c,
        "unknown": unknown,
        "short": short,
        "unallocated": unallocated,
        "unallocated_count": unallocated_count,
    }


def day_totals(site, start, end, payer=None):
    source = Line.objects.filter(site=site, run__received__range=(start, end)).exclude(
        run__status="void"
    )
    cash = Credit.objects.filter(site=site, posted__range=(start, end), voided=False)
    if payer:
        source = source.filter(run__payer=payer)
        cash = cash.filter(payer=payer)
    days = {}
    for i in range((end - start).days + 1):
        date = start + timedelta(days=i)
        days[date] = {
            "day": date,
            "allowed": 0,
            "advised": 0,
            "cash": 0,
            "tax": 0,
            "adjustment": 0,
            "lines": 0,
            "entries": 0,
        }
    by_receipt = (
        source.order_by()
        .values("run__received")
        .annotate(
            allowed=Sum("gross"),
            advised=Sum("net"),
            withheld=Sum("tax"),
            offsets=Sum("adjustment"),
            lines=Count("pk"),
        )
    )
    for received, gross, net, tax, adjustment, lines in by_receipt.values_list(
        "run__received", "allowed", "advised", "withheld", "offsets", "lines"
    ):
        d = days[received]
        d["allowed"] += gross
        d["advised"] += net
        d["tax"] += tax
        d["adjustment"] += adjustment
        d["lines"] += lines
    by_posting = cash.order_by().values("posted").annotate(value=Sum("amount"), entries=Count("pk"))
    for posted, amount, entries in by_posting.values_list("posted", "value", "entries"):
        d = days[posted]
        d["cash"] += amount
        d["entries"] += entries
    return list(days.values())


def totals(rows):
    return {
        k: sum(row[k] for row in rows)
        for k in ("allowed", "advised", "cash", "tax", "adjustment", "lines", "entries")
    }
