"""The only writer for money. All public entry points require the transaction's active site."""

from collections import defaultdict
from datetime import date
from itertools import batched

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from desk.models import Allocation, Approval, Claim, Coverage, Credit, Issue, Line, Payer, Run
from desk.services.base import (
    ACCOUNTS,
    BILLING,
    Conflict,
    Invalid,
    acquire,
    audit,
    available_owners,
    current,
    digest,
    require,
)
from desk.services.intake import as_uuid, count, day, fingerprint, money, token, verify_sources
from desk.services.reviews import (
    K,
    S,
    clear_deadline,
    create_issue,
    post_issues,
    refresh_allowance,
    sync_balance,
)


def active_lines(site):
    return Line.objects.filter(site=site).exclude(run__status=Run.Status.VOID)


def allocated(item):
    return item.allocations.aggregate(total=Sum("amount"))["total"] or 0


def remaining(item):
    return (item.amount if isinstance(item, Credit) else item.net) - allocated(item)


def touch(actor, run, reason):
    if run.status == "void":
        raise Conflict("The run has been voided.")
    if run.status != "review":
        audit(actor, "run.reopened", run, reason, {"from": run.status})
    for request in Approval.objects.filter(
        site=actor.site, kind__in=("close", "cancel"), target=run.id, state="pending"
    ):
        request.state, request.reason, request.decided_at = "stale", "changed", timezone.now()
        request.save(update_fields=["state", "reason", "decided_at"])
        audit(
            actor,
            "approval.stale",
            run,
            "A pending review no longer matches its source.",
            {"request": str(request.pk), "reason": request.reason},
        )
    run.version += 1
    run.status = "review"
    run.save(update_fields=["version", "status"])


def touch_claim(actor, claim, reason):
    for run in (
        Run.objects.filter(site=actor.site, lines__claim=claim).exclude(status="void").distinct()
    ):
        touch(actor, run, reason)


def named_refs(run):
    """The advice's own reference and those of the voided advices it replaced.

    A replacement needs a new reference, but the bank can still quote the original.
    """
    refs = [run.ref]
    while run.replaces_id:
        run = run.replaces
        refs.append(run.ref)
    return refs


def current_ref(payer, ref):
    """Follow a bank reference through any replacements to the latest advice."""
    run = Run.objects.filter(site=payer.site_id, payer=payer, ref=ref).first()
    while run:
        ref = run.ref
        run = Run.objects.filter(site=payer.site_id, replaces=run).first()
    return ref


def paid_claim(site, claim):
    return Issue.objects.filter(
        site=site, line__claim=claim, kind=K.ALLOWANCE, state=S.RESOLVED, outcome="paid"
    ).exists()


LINE_FIELDS = (
    "token",
    "kind",
    "gross",
    "tax",
    "adjustment",
    "adjustment_type",
    "evidence",
    "net",
    "reason",
)


def initial_lines(actor, run, rows, owners, bank_owners):
    """A bounded import of wholly new claims has no historical links to recalculate."""
    claims = Claim.objects.bulk_create(
        [
            Claim(
                site=actor.site,
                payer=run.payer,
                token=row["claim"],
                expected=row["expected"],
                basis=row["basis"],
                evidence=row["evidence"],
                verified_by=actor if row["expected"] is not None else None,
            )
            for row in rows
        ]
    )
    lines = Line.objects.bulk_create(
        [
            Line(site=actor.site, run=run, claim=claim, **{k: row[k] for k in LINE_FIELDS})
            for claim, row in zip(claims, rows, strict=True)
        ]
    )
    issues = []
    for line in lines:
        if line.net:
            create_issue(
                actor,
                K.CASH,
                line.net,
                line=line,
                action="allocate",
                owners=bank_owners,
                batch=issues,
            )
        if line.tax:
            create_issue(
                actor, K.TAX, line.tax, line=line, action="tax", owners=bank_owners, batch=issues
            )
        gap = line.claim.expected - line.gross if line.claim.expected is not None else None
        if gap is None or gap:
            create_issue(
                actor, K.ALLOWANCE, gap, line=line, action="tariff", owners=owners, batch=issues
            )
    post_issues(actor, issues)


@transaction.atomic
def post(actor, data):
    site = actor.site
    require(actor, BILLING if data["kind"] == "advice" else ACCOUNTS)
    acquire(site.pk)
    payer = verify_sources(site, data)
    bank_owners = available_owners(actor, banking=True)
    fp = fingerprint(data)
    if data["kind"] == "bank":
        credits = Credit.objects.bulk_create(
            [
                Credit(site=site, payer=payer, entered_by=actor, source=data["source"], **row)
                for row in data["rows"]
            ]
        )
        issues = []
        for credit in credits:
            create_issue(
                actor,
                K.UNAPPLIED,
                credit.amount,
                credit=credit,
                action="allocate",
                owners=bank_owners,
                batch=issues,
            )
        post_issues(actor, issues)
        audit(
            actor,
            "bank.imported",
            credits[0],
            f"Posted {len(credits)} bank entries.",
            {
                "count": data["count"],
                "amount": data["net"],
                "fingerprint": fp,
                "entries": [str(c.pk) for c in credits],
            },
        )
        return credits[0]
    owners = available_owners(actor)
    replacement = (
        Run.objects.get(site=site, payer=payer, ref=data["replaces"]) if data["replaces"] else None
    )
    run = Run.objects.create(
        site=site,
        payer=payer,
        ref=data["ref"],
        source=data["source"],
        entered_by=actor,
        decision=date.fromisoformat(data["decision"]),
        received=date.fromisoformat(data["received"]),
        replaces=replacement,
        line_count=data["count"],
        gross_control=data["gross"],
        net_control=data["net"],
        fingerprint=fp,
    )
    rows = data["rows"]
    if (
        not replacement
        and all(row["kind"] == "initial" and not row["adjustment"] for row in rows)
        and not Claim.objects.filter(
            site=site, payer=payer, token__in=[r["claim"] for r in rows]
        ).exists()
    ):
        initial_lines(actor, run, rows, owners, bank_owners)
        rows = []
    for row in rows:
        claim, created = Claim.objects.get_or_create(
            site=site,
            payer=payer,
            token=row["claim"],
            defaults={
                "expected": row["expected"],
                "basis": row["basis"],
                "evidence": row["evidence"],
                "verified_by": actor if row["expected"] is not None else None,
            },
        )
        if (
            not created
            and row["kind"] == "initial"
            and (
                claim.expected != row["expected"]
                or (claim.basis != Claim.Basis.ADJUSTED and claim.basis != row["basis"])
            )
        ):
            raise Conflict(
                "A replacement must preserve the original expectation. Correct it separately with approval."
            )
        if not created:
            touch_claim(actor, claim, "A supplement changed a linked claim.")
        prior = None
        if row["adjustment"]:
            prior = Line.objects.select_related("claim").get(
                site=site, run__payer=payer, run__ref=row["prior_run"], token=row["prior_line"]
            )
        line = Line.objects.create(
            site=site, run=run, claim=claim, prior=prior, **{k: row[k] for k in LINE_FIELDS}
        )
        sync_balance(actor, K.CASH, line.net, line=line, owners=bank_owners)
        if line.tax:
            create_issue(actor, K.TAX, line.tax, line=line, action="tax", owners=bank_owners)
        if prior:
            create_issue(
                actor,
                K.ADJUSTMENT,
                line.adjustment,
                line=line,
                action="verify",
                owners=bank_owners,
                evidence=line.evidence,
            )
            paid_offset = line.adjustment_type == "offset" and paid_claim(site, prior.claim)
            if line.adjustment_type == "clawback" or paid_offset:
                touch_claim(actor, prior.claim, "A later payment offsets this claim.")
                refresh_allowance(
                    actor,
                    prior.claim,
                    force=True,
                    reason="A later debit reopened the earlier review.",
                    owners=owners,
                )
            else:
                touch(actor, prior.run, "A linked adjustment referenced this advice.")
        # Any further payment needs its own evidence, even when it leaves the gross unchanged.
        recheck = line.kind == "supplement" and line.net > 0 and paid_claim(site, claim)
        refresh_allowance(
            actor,
            claim,
            force=recheck,
            reason="A supplement changed the evidence for this claim.",
            owners=owners,
        )
    if (
        sum(run.lines.values_list("net", flat=True)) != run.net_control
        or sum(run.lines.values_list("gross", flat=True)) != run.gross_control
    ):
        raise Conflict("Control check failed. The entire import has been stopped.")
    audit(
        actor,
        "run.imported",
        run,
        f"Posted {run.ref} with {run.line_count} advice lines.",
        {
            "gross": run.gross_control,
            "net": run.net_control,
            "fingerprint": fp,
            "source": run.source,
            "payer": str(payer.pk),
        },
    )
    return run


def _match_effects(actor, credit, line, amount, evidence, original=None):
    effect = Allocation.objects.create(
        site=actor.site,
        line=line,
        credit=credit,
        maker=actor,
        evidence=evidence,
        amount=amount,
        reverses=original,
    )
    credit.version += 1
    credit.save(update_fields=["version"])
    touch(actor, line.run, "A bank allocation changed the close.")
    sync_balance(actor, K.CASH, remaining(line), line=line)
    sync_balance(actor, K.UNAPPLIED, remaining(credit), credit=credit)
    if original and line.kind == "supplement":
        claim = line.claim
        if paid_claim(actor.site, claim):
            refresh_allowance(
                actor, claim, force=True, reason="A receipt supporting resolution was reversed."
            )
            touch_claim(actor, claim, "A receipt supporting a prior resolution was reversed.")
    for issue in Issue.objects.filter(site=actor.site, line=line, rule__trigger="receipt").exclude(
        state=S.RESOLVED
    ):
        clear_deadline(actor, issue, "The linked receipt changed. Reconfirm the trigger.")
    audit(
        actor,
        "bank.reversed" if original else "bank.allocated",
        line.run,
        ("Reversed" if original else "Matched") + f" {credit.token} · {line.token}.",
        {
            "allocation": str(effect.id),
            "credit": str(credit.id),
            "line": str(line.id),
            "amount": amount,
            "evidence": evidence,
            "reverses": str(original.id) if original else None,
        },
    )
    return effect


def allocate(actor, credit_id, line_id, amount, evidence, credit_version, run_version):
    require(actor, ACCOUNTS)
    acquire(actor.site_id)
    credit = Credit.objects.select_for_update().get(site=actor.site, pk=credit_id, voided=False)
    line = active_lines(actor.site).select_related("run").get(pk=line_id)
    if credit.payer_id != line.run.payer_id:
        raise Invalid("Bank and advice must belong to the same payer.")
    current(credit, credit_version)
    current(line.run, run_version)
    if not isinstance(amount, int) or amount == 0:
        raise Invalid("Enter a non-zero amount.")
    for balance in (remaining(line), remaining(credit)):
        if balance * amount <= 0 or abs(amount) > abs(balance):
            raise Invalid("Use the same direction and stay within both remaining balances.")
    return _match_effects(actor, credit, line, amount, token(evidence))


def reverse(actor, original, evidence):
    if (
        original.reverses_id
        or Allocation.objects.filter(site=actor.site, reverses=original).exists()
    ):
        raise Conflict("This allocation is already reversed.")
    return _match_effects(
        actor, original.credit, original.line, -original.amount, token(evidence), original
    )


def revise(actor, claim, proposed):
    prior = {"expected": claim.expected, "basis": claim.basis, "proof": claim.evidence}
    claim.expected = proposed["expected"]
    claim.evidence = proposed["evidence"]
    claim.basis = "adjusted"
    claim.verified_by = actor
    claim.version += 1
    claim.save(update_fields=["expected", "evidence", "basis", "verified_by", "version"])
    touch_claim(actor, claim, "Expected payer share changed after approval.")
    refresh_allowance(actor, claim, reason="Finance revised the expected payer share.")
    audit(
        actor,
        "claim.revised",
        claim,
        "Approved revised expectation.",
        {"prior": prior, "new": proposed},
    )


def void_entry(actor, target):
    if isinstance(target, Credit):
        if target.voided or allocated(target):
            raise Conflict("Reverse the allocations before voiding a bank entry.")
        target.voided = True
        target.version += 1
        target.save(update_fields=["voided", "version"])
        work = target.issues.all()
    else:
        if target.status == "void" or any(allocated(x) for x in target.lines.all()):
            raise Conflict("Reverse each allocation before voiding this advice.")
        for line in target.lines.all():
            if (
                line.kind == "initial"
                and active_lines(actor.site).filter(claim=line.claim, kind="supplement").exists()
            ) or line.offsets.exclude(run__status="void").exists():
                raise Invalid(
                    "Resolve linked adjustments and supplements before voiding this advice."
                )
        touch(actor, target, "Finance voided the source.")
        target.status = "void"
        target.save(update_fields=["status"])
        work = Issue.objects.filter(site=actor.site, line__run=target)
        for line in target.lines.filter(kind="supplement").select_related("claim"):
            refresh_allowance(actor, line.claim, force=True, reason="Supplement was voided.")
            touch_claim(actor, line.claim, "Supplement was voided.")
        for line in target.lines.filter(
            adjustment_type="clawback", prior__isnull=False
        ).select_related("prior__claim"):
            for issue in Issue.objects.filter(
                site=actor.site, line__claim=line.prior.claim, kind=K.ALLOWANCE
            ).exclude(state=S.RESOLVED):
                audit(
                    actor,
                    "exception.noted",
                    issue,
                    "Linked clawback was voided. Reconfirm this review.",
                    {"run": str(target.pk), "line": str(line.pk)},
                )
    for issue in work.exclude(state=S.RESOLVED):
        issue.state = S.RESOLVED
        issue.outcome = "void"
        issue.action = "closed"
        issue.version += 1
        issue.save()
        audit(actor, "exception.voided", issue, "Original source voided.")
    audit(actor, "source.voided", target, "Voided a source record. Original retained.")


def period_controls(site, windows):
    """Check one period per payer without two extra queries per payer.

    Keep the row order and tuple format stable across old and new source confirmations.
    Bound the number of disjoint date windows in any one statement.
    """
    periods = defaultdict(list)
    for payer_id, dates in windows.items():
        periods[dates].append(payer_id)
    controls = {}
    for group in batched(periods.items(), 32, strict=False):
        runs = defaultdict(list)
        credits = defaultdict(list)
        advice_dates = Q()
        posted_dates = Q()
        for dates, payers in group:
            advice_dates |= Q(payer_id__in=payers, received__range=dates)
            posted_dates |= Q(payer_id__in=payers, posted__range=dates)
        advice = (
            Run.objects.filter(advice_dates, site=site)
            .exclude(status=Run.Status.VOID)
            .order_by("pk")
            .values_list("payer_id", "id", "line_count", "net_control", "fingerprint")
        )
        bank = (
            Credit.objects.filter(posted_dates, site=site, voided=False)
            .order_by("pk")
            .values_list("payer_id", "id", "amount")
        )
        for row in advice:
            runs[row[0]].append(row[1:])
        for row in bank:
            credits[row[0]].append(row[1:])
        for _, payers in group:
            for pk in payers:
                controls[pk] = _control_totals(runs[pk], credits[pk])
    return controls


def control_values(site, payer, start, end):
    return period_controls(site, {payer.pk: (start, end)})[payer.pk]


def _control_totals(runs, credits):
    return {
        "line_count": sum(r[1] for r in runs),
        "advice_total": sum(r[2] for r in runs),
        "credit_count": len(credits),
        "cash_total": sum(c[1] for c in credits),
        "fingerprint": digest([runs, credits]),
    }


def coverage(actor, fields):
    require(actor, ACCOUNTS)
    payer = Payer.objects.get(site=actor.site, pk=as_uuid(fields.get("payer")))
    start = day(fields.get("start"), "start date")
    end = day(fields.get("end"), "end date")
    if start > end or (end - start).days > 92:
        raise Invalid("Select an ordered period of up to 93 days.")
    expected = {
        "line_count": count(fields.get("line_count"), "advice lines", zero=True, limit=99999),
        "advice_total": money(fields.get("advice_total"), "advice net", signed=True),
        "credit_count": count(fields.get("credit_count"), "bank entries", zero=True, limit=99999),
        "cash_total": money(fields.get("cash_total"), "bank net", signed=True),
    }
    actual = control_values(actor.site, payer, start, end)
    if any(actual[k] != v for k, v in expected.items()):
        raise Invalid(
            "Source count or net amount differs. Review missing, duplicate or voided records."
        )
    item = Coverage.objects.create(
        site=actor.site,
        verifier=actor,
        payer=payer,
        start=start,
        end=end,
        evidence=token(fields.get("evidence")),
        **actual,
    )
    audit(
        actor,
        "source.checked",
        item,
        f"Verified {payer.code} source coverage.",
        {**actual, "from": start.isoformat(), "to": end.isoformat()},
    )
    return item


def coverage_windows(run):
    """Cover the advice, active receipts and open deposits naming the advice or one it replaced.

    Prefers the newest valid single window spanning [min, max]. If no single valid check covers
    the full span (such as late receipts posted >92 days after advice receipt), selects valid
    non-stale checks covering each remaining date.
    """
    dates = sorted(
        {
            run.received,
            *Allocation.objects.filter(
                site=run.site, line__run=run, reverses__isnull=True, reversal__isnull=True
            ).values_list("credit__posted", flat=True),
            *Issue.objects.filter(
                site=run.site,
                kind=K.UNAPPLIED,
                credit__payer=run.payer,
                credit__reference__in=named_refs(run),
                credit__voided=False,
            )
            .exclude(state=S.RESOLVED)
            .values_list("credit__posted", flat=True),
        }
    )
    candidates = list(
        Coverage.objects.filter(
            site=run.site, payer=run.payer, start__lte=dates[-1], end__gte=dates[0]
        ).select_related("verifier__user")
    )
    checked = {}

    def is_valid(item):
        key = (item.start, item.end)
        if key not in checked:
            checked[key] = control_values(run.site, run.payer, item.start, item.end)["fingerprint"]
        return item.fingerprint == checked[key]

    for item in candidates:
        if item.start <= dates[0] and item.end >= dates[-1] and is_valid(item):
            return [item]
    uncovered = set(dates)
    selected = []
    for item in candidates:
        hit = {d for d in uncovered if item.start <= d <= item.end}
        if hit and is_valid(item):
            selected.append(item)
            uncovered -= hit
            if not uncovered:
                return sorted(selected, key=lambda c: (c.start, c.end, str(c.pk)))
    return []


def latest_coverage(run):
    windows = coverage_windows(run)
    return windows[0] if windows else None
