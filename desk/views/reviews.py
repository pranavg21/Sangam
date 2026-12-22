from django.contrib import messages
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from desk import ui
from desk.commands import command, sensitive
from desk.models import Approval, Audit, Issue, Membership, Rule
from desk.services import approval, ledger, reviews
from desk.services.base import BILLING, Invalid, active_members, require
from desk.services.intake import as_uuid
from desk.views.ledger import decisions


@require_GET
def exceptions(request):
    status = request.GET.get("status", "open")
    kind = request.GET.get("kind", "")
    mine = request.GET.get("owner", "")
    q = request.GET.get("q", "").strip()[:40]
    payer = request.GET.get("payer", "")
    source = reviews.review_rows(request.site, open_only=status != "resolved")
    if status == "resolved":
        source = source.filter(state="resolved").order_by("-updated")
    if kind:
        source = source.filter(kind=kind)
    if mine == "me":
        source = source.filter(Q(owner=request.actor) | Q(deputy=request.actor))
    if q:
        source = source.filter(
            Q(line__claim__token__icontains=q)
            | Q(credit__token__icontains=q)
            | Q(line__run__ref__icontains=q)
            | Q(owner__user__first_name__icontains=q)
        )
    active = None
    if payer:
        active = ui.payers(request.site).get(pk=as_uuid(payer))
        source = source.filter(Q(line__run__payer=active) | Q(credit__payer=active))
    records = reviews.rank_reviews(source)
    if status == "today":
        records = records.filter(sort_order__lte=2)
    elif status == "unknown":
        records = records.filter(kind__in=("allowance", "query"), due__isnull=True)
    elif status == "resolved":
        records = records.order_by("-updated", "pk")
    current_page = ui.page(request, records)
    items = list(current_page.object_list)
    reviews.prioritize(items)
    current_page.object_list = items
    return render(
        request,
        "reviews/list.html",
        {
            "title": "Exceptions",
            "page": current_page,
            "status": status,
            "kind": kind,
            "owner": mine,
            "q": q,
            "kinds": Issue.Kind.choices,
            "active_payer": active,
            "payers": ui.payers(request.site),
        },
    )


def issue_object(request, id):
    return reviews.review_rows(request.site, open_only=False).get(pk=id)


@require_GET
def exception(request, id):
    row = issue_object(request, id)
    reviews.prioritize([row])
    eligible = (
        active_members()
        .filter(site=request.site, valid_until=None)
        .exclude(role="auditor")
        .order_by("user__first_name")
    )
    rules = list(reviews.applicable_rules(row)) if row.needs_rule else []
    rule = rules[0] if len(rules) == 1 else None
    dates = sorted(reviews.dates_for(row, rule.trigger)) if rule else []
    states = [
        (value, label)
        for value, label in Issue.State.choices
        if value in reviews.TRANSITIONS[row.state]
    ]
    live = row.line.run.status != "void" if row.line_id else not row.credit.voided
    allowed = live and (
        request.actor.role == "finance" or request.actor.id in (row.owner_id, row.deputy_id)
    )
    outcomes = reviews.OUTCOMES.copy()
    if not approval.confirmed_payment(row):
        outcomes.pop("paid")
    return render(
        request,
        "reviews/item.html",
        {
            "title": row.get_kind_display(),
            "r": row,
            "rule": rule,
            "dates": dates,
            "allowed": allowed,
            "cash": row.kind in ("cash", "unapplied"),
            "members": eligible,
            "states": states,
            "actions": {k: v for k, v in reviews.ACTIONS.items() if k != "closed"},
            "outcomes": outcomes,
            "history": Audit.objects.filter(site=request.site, subject=id).select_related(
                "actor__user"
            )[:30],
            "requests": decisions(request.site, id),
        },
    )


@command
def update(request, id):
    row = issue_object(request, id)
    if row.line_id and row.line.run.status == "void" or row.credit_id and row.credit.voided:
        raise Invalid("The source was voided.")
    was_closed = row.state == "resolved"
    reviews.update_issue(request.actor, row, request.POST)
    if was_closed and row.line_id:
        reason = "A resolved item was reopened."
        if row.kind == "allowance":
            # Every advice on the claim lists its allowance question at close.
            ledger.touch_claim(request.actor, row.line.claim, reason)
        else:
            ledger.touch(request.actor, row.line.run, reason)
    messages.success(request, "The next action and handoff were saved.")
    return redirect("exception", row.pk)


@command
def verify_deadline(request, id):
    row = issue_object(request, id)
    reviews.verify_deadline(request.actor, row, request.POST)
    messages.success(request, "Deadline verified against the approved agreement.")
    return redirect("exception", row.pk)


@require_GET
def rules(request):
    records = (
        Rule.objects.filter(site=request.site)
        .select_related("payer", "maker__user", "approver__user")
        .order_by("payer__name", "-version")
    )
    return render(
        request, "reviews/rules.html", {"title": "Payer rules", "page": ui.page(request, records)}
    )


@require_GET
def rule(request, id):
    row = Rule.objects.select_related("payer", "maker__user", "approver__user").get(
        site=request.site, pk=id
    )
    return render(
        request,
        "reviews/rule.html",
        {
            "title": row.alias,
            "r": row,
            "requests": decisions(request.site, id),
            "revisions": Rule.objects.filter(
                site=request.site, payer=row.payer, scope=row.scope
            ).exclude(pk=id),
        },
    )


@require_GET
def rule_new(request):
    require(request.actor, BILLING)
    return render(
        request,
        "reviews/new_rule.html",
        {
            "title": "New payer rule",
            "payers": ui.payers(request.site),
            "triggers": Rule.Trigger.choices,
            "calendars": Rule.Calendar.choices,
        },
    )


@command
def apply_rule(request):
    item = approval.new_rule(request.actor, request.POST)
    messages.success(request, "Agreement submitted for independent activation.")
    return redirect("approval", item.pk)


@require_GET
def approvals(request):
    state = request.GET.get("state", "pending")
    records = Approval.objects.filter(site=request.site).select_related(
        "maker__user", "reviewer__user"
    )
    if request.actor.role != "finance":
        records = records.exclude(kind="access")
    if state in ("pending", "approved", "returned", "stale"):
        records = records.filter(state=state)
    if kind := request.GET.get("kind", ""):
        records = records.filter(kind=kind)
    return render(
        request,
        "reviews/approvals.html",
        {
            "title": "Approvals",
            "state": state,
            "page": ui.page(request, records),
            "kinds": Approval.Type.choices,
            "kind": kind,
            "states": ["pending", "approved", "returned", "stale", "all"],
        },
    )


def approval_object(request, id):
    return Approval.objects.select_related("maker__user", "reviewer__user").get(
        site=request.site, id=id
    )


@require_GET
def decision(request, id):
    item = approval_object(request, id)
    subject = approval.TARGETS[item.kind].objects.get(site=request.site, id=item.target)
    if item.kind == "access":
        require(request.actor)
    route = {
        "reversal": ("credit", subject.credit_id if item.kind == "reversal" else None),
        "expectation": (
            "line",
            subject.lines.order_by("created").first().pk if item.kind == "expectation" else None,
        ),
        "resolve": ("exception", subject.id),
        "void": ("credit", subject.id),
        "rule": ("rule", subject.id),
        "access": ("member", subject.id),
    }.get(item.kind, ("run", subject.id))
    own = (
        item.kind == "access" and subject.user_id == request.actor.user_id
    ) or item.maker_id == request.actor.id
    prepared = str(request.actor.user_id) in item.payload.get("preparers", [])
    return render(
        request,
        "reviews/decision.html",
        {
            "title": item.get_kind_display(),
            "a": item,
            "subject": subject,
            "route": route,
            "own": own,
            "prepared": prepared,
            "snapshot": item.payload if item.kind == "close" else None,
        },
    )


@command
def change(request, kind, id):
    if kind not in approval.TARGETS or kind in ("rule", "close"):
        raise Http404
    if kind == "access" and not request.fresh:
        raise Invalid("Verify your identity again before requesting an access change.")
    target = approval.TARGETS[kind].objects.get(site=request.site, pk=id)
    item = approval.propose_change(request.actor, kind, target, request.POST)
    messages.success(request, "Request submitted. An independent finance lead must review it.")
    return redirect("approval", item.pk)


@sensitive
@command
def decide(request, id):
    item = approval_object(request, id)
    if request.POST.get("decision") == "approve" and request.POST.get("checked") != "yes":
        raise Invalid("Check the evidence before approving.")
    approval.decide(
        request.actor, item, request.POST.get("decision"), request.POST.get("reason", "")
    )
    item.refresh_from_db()
    if item.state == "stale":
        messages.warning(request, "The source changed. Start a fresh review before signing.")
    else:
        messages.success(
            request,
            "Approval recorded." if item.state == "approved" else "Returned for correction.",
        )
    return redirect("approval", item.pk)


@require_GET
def team(request):
    rows = (
        Membership.objects.filter(site=request.site)
        .select_related("user")
        .order_by("-active", "user__first_name")
    )
    return render(
        request,
        "reviews/team.html",
        {"title": "Team & access", "members": rows, "now": timezone.now()},
    )


@require_GET
def member(request, id):
    require(request.actor)
    obj = Membership.objects.select_related("user").get(site=request.site, id=id)
    active = reviews.review_rows(request.site).filter(Q(owner=obj) | Q(deputy=obj))
    return render(
        request,
        "reviews/member.html",
        {
            "title": obj.name,
            "person": obj,
            "requests": decisions(request.site, id),
            "roles": Membership.Role.choices,
            "work": active.count(),
        },
    )


@require_GET
def activity(request):
    kind = request.GET.get("type", "")
    q = request.GET.get("q", "").strip()[:40]
    records = Audit.objects.filter(site=request.site).select_related("actor__user")
    if kind:
        records = records.filter(kind__startswith=kind + ".")
    if q:
        records = records.filter(
            Q(summary__icontains=q)
            | Q(actor__user__first_name__icontains=q)
            | Q(digest__startswith=q)
        )
    return render(
        request,
        "reviews/activity.html",
        {
            "title": "Activity log",
            "page": ui.page(request, records, 25),
            "group": kind,
            "groups": [
                "import",
                "run",
                "bank",
                "approval",
                "exception",
                "rule",
                "source",
                "deadline",
                "claim",
                "export",
                "team",
                "change",
                "handoff",
                "assurance",
            ],
            "q": q,
        },
    )
