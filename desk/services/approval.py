"""A maker never signs their own financial change. Staleness is a review outcome."""

import re
from datetime import time

from django.db.models import Max, Q
from django.utils import timezone

from desk.models import (
    Allocation,
    Approval,
    Claim,
    Close,
    Credit,
    Issue,
    Membership,
    Payer,
    Rule,
    Run,
)
from desk.queries import CLOSED, close_evidence
from desk.services import ledger
from desk.services.base import (
    ACCOUNTS,
    BILLING,
    FINANCE,
    READONLY,
    Conflict,
    Invalid,
    active_members,
    audit,
    audit_many,
    current,
    digest,
    eligible_owners,
    require,
)
from desk.services.intake import as_uuid, choice, count, day, money, token
from desk.services.reviews import OUTCOMES, K, S, clear_deadline

T = Approval.Type
TARGETS = {
    T.RULE: Rule,
    T.CLOSE: Run,
    T.EXPECTATION: Claim,
    T.REVERSAL: Allocation,
    T.VOID: Credit,
    T.CANCEL: Run,
    T.RESOLVE: Issue,
    T.ACCESS: Membership,
    T.REOPEN: Run,
}


def request_approval(actor, kind, target, label, payload, version):
    if Approval.objects.filter(
        site=actor.site, state="pending", target=target.id, kind=kind
    ).exists():
        raise Conflict("An approval is already pending for this action.")
    item = Approval.objects.create(
        site=actor.site,
        kind=kind,
        target=target.id,
        label=label,
        payload=payload,
        maker=actor,
        digest=digest(version),
    )
    audit(
        actor,
        "approval.requested",
        target,
        f"Requested {item.get_kind_display().lower()}.",
        {"request": str(item.id), "digest": item.digest},
    )
    return item


def new_rule(actor, fields):
    require(actor, BILLING)
    payer = Payer.objects.get(pk=as_uuid(fields.get("payer")), site=actor.site, enabled=True)
    start = day(fields.get("valid_from"), "effective date", future=True)
    end = day(fields.get("valid_to"), "end date", future=True, optional=True)
    if end and end < start:
        raise Invalid("The agreement end must follow the start.")
    version = 1 + (payer.rules.aggregate(last=Max("version"))["last"] or 0)
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", fields.get("cutoff", "")):
        raise Invalid("Enter the submission time in 24-hour format.")
    holidays = [
        day(v.strip(), "holiday", future=True).isoformat()
        for v in fields.get("holidays", "").split(",")
        if v.strip()
    ]
    if len(holidays) > 100:
        raise Invalid("Check the holiday list.")
    if fields.get("calendar") == "all" and holidays:
        raise Invalid("Holiday exclusions apply only to weekdays. Review calendar terms.")
    choice(fields.get("inclusive"), ("yes", "no"), "counting convention")
    choice(fields.get("receipt_required"), ("yes", "no"), "submission evidence")
    scope = choice(fields.get("scope"), [K.ALLOWANCE, K.QUERY], "scope")
    event = choice(fields.get("trigger"), Rule.Trigger.values, "trigger")
    if (event == "query") != (scope == K.QUERY):
        raise Invalid("Use query receipt only for payer queries.")
    if fields.get("checked") != "yes":
        raise Invalid("Review the signed agreement and amendments before submitting.")
    r = Rule.objects.create(
        site=actor.site,
        payer=payer,
        maker=actor,
        version=version,
        alias=token(fields.get("alias"), "agreement alias"),
        clause=token(fields.get("clause"), "clause"),
        evidence=token(fields.get("evidence")),
        scope=scope,
        valid_from=start,
        valid_to=end,
        trigger=event,
        days=count(fields.get("days"), "period", limit=366),
        inclusive=fields.get("inclusive") == "yes",
        calendar=choice(fields.get("calendar"), Rule.Calendar.values, "calendar"),
        holidays=sorted(set(holidays)),
        cutoff=time.fromisoformat(fields["cutoff"]),
        channel=choice(fields.get("channel"), {"portal", "letter", "email"}, "channel"),
        receipt_required=fields.get("receipt_required") == "yes",
    )
    return request_approval(
        actor,
        T.RULE,
        r,
        f"{payer.code} · {r.alias} · v{version}",
        {
            "payer": payer.name,
            "agreement": r.alias,
            "clause": r.clause,
            "evidence": r.evidence,
            "scope": scope,
            "trigger": r.get_trigger_display(),
            "period": f"{r.days} days",
            "start": str(start),
            "end": str(end) if end else "Open",
            "count_first_day": r.inclusive,
            "calendar": r.get_calendar_display(),
            "holidays": ", ".join(r.holidays),
            "channel": r.channel,
            "receipt_required": r.receipt_required,
            "cutoff": r.cutoff.strftime("%H:%M IST"),
        },
        r.version,
    )


def activate_rule(actor, rule):
    if rule.approver_id:
        raise Conflict("This rule already has a decision.")
    older = Rule.objects.filter(
        site=actor.site,
        payer=rule.payer,
        scope=rule.scope,
        approved_at__isnull=False,
        superseded_at__isnull=True,
    ).filter(Q(valid_to__isnull=True) | Q(valid_to__gte=rule.valid_from))
    if rule.valid_to:
        older = older.filter(valid_from__lte=rule.valid_to)
    RULE_TERMS = (
        "trigger",
        "days",
        "inclusive",
        "calendar",
        "holidays",
        "cutoff",
        "channel",
        "receipt_required",
    )
    superseded = []
    for other in older:
        if other.valid_from != rule.valid_from or other.version > rule.version:
            raise Invalid(
                "This overlaps a different effective period or a newer rule. Reject it and submit corrected dates."
            )
        other.superseded_at = timezone.now()
        other.save(update_fields=["superseded_at"])
        superseded.append(other)
    rule.approver = actor
    rule.approved_at = timezone.now()
    rule.save(update_fields=["approver", "approved_at"])
    # A disjoint period cannot invalidate an already verified deadline. Only
    # records bound to a retired version need to be reconsidered.
    affected = (
        Issue.objects.filter(
            site=actor.site,
            rule__in=superseded,
            kind=rule.scope,
        )
        .exclude(state=S.RESOLVED)
        .select_related("line__run", "rule")
    )
    for issue in affected.iterator(chunk_size=200):
        previous = issue.rule
        decision = issue.line.run.decision
        if (
            rule.valid_from <= decision
            and (rule.valid_to is None or decision <= rule.valid_to)
            and all(getattr(previous, field) == getattr(rule, field) for field in RULE_TERMS)
        ):
            issue.rule = rule
            issue.version += 1
            issue.save(update_fields=["rule", "version", "updated"])
            audit(
                actor,
                "deadline.rebound",
                issue,
                "Retained the verified cutoff under identical terms.",
                {
                    "previous": str(previous.pk),
                    "rule": str(rule.pk),
                    "due": issue.due.isoformat() if issue.due else None,
                },
            )
        else:
            clear_deadline(actor, issue, "Agreement changed. Verify the governing event again.")
    audit(
        actor,
        "rule.activated",
        rule,
        "Approved a new agreement version.",
        {"version": rule.version},
    )


def propose_close(actor, run, fields, *, snapshot=None):
    require(actor, ACCOUNTS, BILLING)
    current(run, fields.get("version", 0))
    if fields.get("verified") != "yes":
        raise Invalid("Confirm that the source totals and exception handoff were checked.")
    if snapshot is None:
        snapshot = close_evidence(actor.site, run)
    item = request_approval(actor, T.CLOSE, run, run.ref, snapshot, snapshot)
    run.status = "ready"
    run.save(update_fields=["status"])
    return item


def propose_change(actor, kind, target, fields):
    proof = token(fields.get("evidence"))
    data = {"evidence": proof}
    if kind == T.REVERSAL:
        require(actor, ACCOUNTS)
        if target.reverses_id or hasattr(target, "reversal"):
            raise Invalid("Only live allocations can be reversed.")
        data.update(amount=target.amount, advice=target.line.run.ref, token=target.credit.token)
        label = target.line.token + " · " + target.credit.token
        version = str(target.pk)
    else:
        current(target, fields.get("version", 0))
        version = target.version
        if kind == T.EXPECTATION:
            require(actor, BILLING)
            data.update(
                previous=target.expected,
                expected=money(fields.get("expected"), "expected"),
                reason=choice(
                    fields.get("reason"),
                    ["tariff", "exclusion", "confirmed", "patient_share", "correction"],
                    "reason",
                ),
            )
            if target.expected == data["expected"]:
                raise Invalid("Enter the revised expectation.")
            label = target.token
        elif kind == T.RESOLVE:
            require(actor, ACCOUNTS, BILLING)
            if target.kind in (K.CASH, K.UNAPPLIED) or target.state == S.RESOLVED:
                raise Invalid("Only open non-cash reviews can be resolved manually.")
            if actor.role != FINANCE and actor.id not in (target.owner_id, target.deputy_id):
                raise Invalid("Only the assigned lead or deputy may request resolution.")
            if target.kind == K.ALLOWANCE and target.line.claim.expected is None:
                raise Invalid("Verify the payer expectation before resolving this difference.")
            outcome = choice(fields.get("outcome"), OUTCOMES, "outcome")
            if outcome == "paid" and not confirmed_payment(target):
                raise Invalid(
                    "A bank-confirmed supplementary receipt is required to claim payment."
                )
            data.update(outcome=outcome, subject=target.get_kind_display(), amount=target.amount)
            label = target.reference
        elif kind == T.VOID:
            require(actor, ACCOUNTS)
            if target.voided or ledger.allocated(target):
                raise Invalid("Only unallocated, active entries can be voided.")
            label = target.token
            data["amount"] = target.amount
        elif kind in (T.CANCEL, T.REOPEN):
            require(actor, BILLING, ACCOUNTS)
            if kind == T.REOPEN and target.status not in CLOSED:
                raise Invalid("Only a signed close can be reopened.")
            if kind == T.CANCEL:
                if target.status != "review":
                    raise Invalid("Only an advice in review can be voided.")
                lines = list(target.lines.select_related("claim"))
                if any(ledger.allocated(line) for line in lines):
                    raise Invalid("Void only after reversing any allocations.")
                for line in lines:
                    if (
                        line.kind == "initial"
                        and ledger.active_lines(actor.site)
                        .filter(claim=line.claim, kind="supplement")
                        .exists()
                    ) or line.offsets.exclude(run__status="void").exists():
                        raise Invalid(
                            "Resolve linked adjustments and supplements before voiding this advice."
                        )
            label = target.ref
            data.update(amount=target.net_control)
        elif kind == T.ACCESS:
            require(actor)
            if target.user_id == actor.user_id or target.valid_until:
                raise Invalid("You cannot change your own assignment or elevate temporary support.")
            role = choice(fields.get("role"), [*Membership.Role.values, "inactive"], "role")
            if (role == target.role and target.active) or (
                role == "inactive" and not target.active
            ):
                raise Invalid("Choose a different role.")
            label = target.name
            data.update(previous=target.role if target.active else "inactive", role=role)
        else:
            raise Invalid("Unknown approval action.")
    return request_approval(actor, kind, target, label, data, version)


def confirmed_payment(item):
    if not item.line_id or item.kind != K.ALLOWANCE or item.amount != 0:
        return False
    lines = list(
        ledger.active_lines(item.site).filter(claim=item.line.claim, kind="supplement", net__gt=0)
    )
    offsets = ledger.active_lines(item.site).filter(
        prior__claim=item.line.claim, adjustment_type__in=("clawback", "offset")
    )
    return (
        bool(lines)
        and not offsets.exists()
        and all(line.gross > line.tax and ledger.remaining(line) == 0 for line in lines)
    )


def reassign(actor, member):
    site = member.site
    others = list(eligible_owners(site.pk).exclude(pk=member.pk).order_by("pk"))
    if len(others) < 2:
        raise Invalid("Keep two permanent operators for the handoff.")
    eligible = {person.pk: person for person in others}
    work = list(
        Issue.objects.filter(site=site)
        .filter(Q(owner=member) | Q(deputy=member))
        .exclude(state=S.RESOLVED)
    )
    events = []
    for issue in work:
        issue.owner = eligible.get(issue.owner_id) or eligible.get(issue.deputy_id) or others[0]
        issue.deputy = next(m for m in others if m.pk != issue.owner_id)
        issue.version += 1
        issue.updated = timezone.now()
        events.append(
            (
                "exception.handoff",
                issue,
                "Reassigned during an access change.",
                {"owner": str(issue.owner_id), "deputy": str(issue.deputy_id)},
            )
        )
    if work:
        Issue.objects.bulk_update(work, ["owner", "deputy", "version", "updated"], batch_size=100)
        audit_many(site.pk, actor, events)


def change_access(actor, member, role):
    if member.role == FINANCE and member.active and role != FINANCE:
        if (
            active_members()
            .filter(site=actor.site, role=FINANCE, valid_until=None)
            .exclude(id=member.id)
            .count()
            < 2
        ):
            raise Invalid("Retain two independent finance reviewers.")
    if role in ("inactive", READONLY):
        reassign(actor, member)
    for pending in Approval.objects.filter(site=actor.site, maker=member, state="pending"):
        stale(actor, pending, "access_changed")
    member.active = role != "inactive"
    if member.active:
        member.role = role
    member.version += 1
    member.save(update_fields=["version", "role", "active"])
    audit(
        actor,
        "team.changed",
        member,
        "Updated site access.",
        {"role": role, "version": member.version},
    )


def stale(actor, request, reason):
    request.state = "stale"
    request.reason = reason
    request.decided_at = timezone.now()
    request.save(update_fields=["state", "reason", "decided_at"])
    if request.kind == "close":
        Run.objects.filter(site=request.site, pk=request.target, status="ready").update(
            status="review"
        )
    audit_many(
        request.site_id,
        actor,
        [
            (
                "approval.stale",
                request.target,
                "A pending review no longer matches its source.",
                {"request": str(request.pk), "reason": reason},
            )
        ],
    )


def decide(actor, item, decision, reason=""):
    require(actor)
    if item.state != "pending":
        raise Conflict("This approval is no longer pending.")
    if item.maker.user_id == actor.user_id:
        raise Invalid("A different finance lead must decide this request.")
    kind = item.kind
    target = TARGETS[kind].objects.get(site=actor.site, pk=item.target)
    if kind == T.ACCESS and target.user_id == actor.user_id:
        raise Invalid("A third person must review changes to your own permissions.")
    if decision == "reject":
        item.reason = choice(
            reason,
            {"evidence", "totals", "incorrect", "duplicate", "scope", "withdrawn"},
            "return reason",
        )
        if kind == T.CLOSE:
            Run.objects.filter(site=actor.site, pk=target.id, status="ready").update(
                status="review"
            )
        item.state = "returned"
    elif decision == "approve":
        if not active_members().filter(pk=item.maker_id).exists():
            stale(actor, item, "maker_unavailable")
            return
        if kind == T.CLOSE:
            if str(actor.user_id) in item.payload["preparers"]:
                raise Invalid(
                    "A different finance lead must review this close. You prepared its advice, bank evidence or source checks."
                )
            try:
                version = close_evidence(actor.site, target)
            except Invalid:
                stale(actor, item, "source_changed")
                return
        elif kind == T.REVERSAL:
            version = None if hasattr(target, "reversal") else str(target.pk)
        else:
            version = target.version
        if digest(version) != item.digest:
            stale(actor, item, "source_changed")
            return
        payload = item.payload
        if kind == T.CLOSE:
            target.status = "exceptions" if payload["exceptions"] else "closed"
            target.version += 1
            target.save(update_fields=["status", "version"])
            Close.objects.create(
                site=actor.site, run=target, approval=item, snapshot=version, digest=item.digest
            )
        elif kind == T.RULE:
            activate_rule(actor, target)
        elif kind == T.RESOLVE:
            if payload["outcome"] == "paid" and not confirmed_payment(target):
                stale(actor, item, "cash_changed")
                return
            target.outcome = payload["outcome"]
            target.action = "closed"
            target.evidence = payload["evidence"]
            target.state = S.RESOLVED
            target.version += 1
            target.save()
            audit(actor, "exception.resolved", target, OUTCOMES[target.outcome], payload)
        elif kind == T.EXPECTATION:
            ledger.revise(actor, target, payload)
        elif kind == T.REVERSAL:
            ledger.reverse(actor, target, payload["evidence"])
        elif kind in (T.VOID, T.CANCEL):
            ledger.void_entry(actor, target)
        elif kind == T.REOPEN:
            ledger.touch(actor, target, "Finance reopened a prior close.")
        elif kind == T.ACCESS:
            change_access(actor, target, payload["role"])
        else:
            raise Invalid("Unsupported decision.")
        item.state = "approved"
    else:
        raise Invalid("Choose approve or return.")
    item.decided_at = timezone.now()
    item.reviewer = actor
    item.save(update_fields=["state", "reason", "decided_at", "reviewer"])
    audit(
        actor,
        "approval." + item.state,
        target,
        f"{item.get_kind_display()} {item.state}.",
        {
            "decision": item.state,
            "reason": item.reason,
            "request": str(item.id),
            "digest": item.digest,
        },
    )
