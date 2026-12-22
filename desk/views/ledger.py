from django.contrib import messages
from django.db.models import BigIntegerField, Case, Exists, F, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Abs, Coalesce
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from desk import queries, ui
from desk.commands import command
from desk.models import Approval, Issue, Line, Run
from desk.services import approval, ledger, reviews
from desk.services.base import BILLING, Conflict, Invalid, current, digest, require
from desk.services.intake import money, token


@require_GET
def settlements(request):
    data = ui.period(request, "all", all_time=True)
    status = request.GET.get("status", "")
    match = request.GET.get("match", "")
    sort = request.GET.get("sort", "newest")
    source = ui.filtered(Run.objects.filter(site=request.site).select_related("payer"), data)
    if status:
        source = source.filter(status=status)
    else:
        source = source.exclude(status="void")
    q = data["q"]
    if q:
        source = source.filter(
            Q(payer__name__icontains=q) | Q(ref__icontains=q) | Q(lines__claim__token__icontains=q)
        ).distinct()
    if sort == "net":
        source = source.order_by("-net_control", "-created")
    if sort == "oldest":
        source = source.order_by("received", "created")
    if match:
        by = {
            "full": Q(paid=F("net")),
            "partial": ~Q(paid=F("net")) & ~Q(paid=0),
            "none": Q(paid=0) & ~Q(net=0),
            "open": ~Q(paid=F("net")),
        }
        if match not in by:
            raise Http404
        matching_lines = (
            Line.objects.filter(site=request.site, run_id=OuterRef("pk"))
            .annotate(paid=queries.line_paid_expr(request.site))
            .filter(by[match])
        )
        source = source.filter(Exists(matching_lines))
    current_page = ui.page(request, source)
    records = queries.cash_summaries(request.site, current_page.object_list)
    return render(
        request,
        "ledger/settlements.html",
        dict(
            data,
            title="Settlements",
            status=status,
            match=match,
            sort=sort,
            statuses=Run.Status.choices,
            page=current_page,
            records=records,
        ),
    )


def decisions(site, id):
    return Approval.objects.filter(site=site, target=id).select_related(
        "maker__user", "reviewer__user"
    )


@require_GET
def run(request, id):
    site = request.site
    obj = queries.run_summary(site, id)
    checks = ledger.latest_coverage(obj)
    pending = decisions(site, id).filter(kind="close", state="pending").first()
    questions = reviews.review_rows(site).filter(
        Q(line__run=obj)
        | Q(line__claim_id__in=[entry.claim_id for entry in obj.items], kind="allowance")
    )
    issues, count, _ = reviews.first_reviews(
        questions, None if request.GET.get("questions") == "all" else 12
    )
    visible = obj.items if request.GET.get("details") == "all" else obj.items[:25]
    suggestions = [
        queries.bank_state(c)
        for c in queries.bank_entries(site).filter(
            payer=obj.payer, voided=False, reference__in=ledger.named_refs(obj)
        )
    ]
    return render(
        request,
        "ledger/run.html",
        {
            "title": obj.ref,
            "r": obj,
            "issues": issues,
            "question_count": count,
            "visible": visible,
            "checks": checks,
            "has_allocations": any(row.active_allocations for row in obj.items),
            "closes": obj.closes.select_related(
                "approval__reviewer__user", "approval__maker__user"
            ),
            "pending": pending,
            "suggestions": [c for c in suggestions if c.remaining],
            "decisions": decisions(site, id),
            "example_code": obj.ref[4:]
            if obj.ref.startswith("ADV-") and len(obj.ref) == 9 and obj.ref[4:].isdigit()
            else "",
        },
    )


@require_GET
def line(request, id):
    site = request.site
    obj = (
        queries.line_data(site).select_related("run__payer", "claim__verified_by__user").get(pk=id)
    )
    entries = list(
        queries.line_data(site).filter(claim=obj.claim).select_related("run").order_by("created")
    )
    active = [e for e in entries if e.run.status != "void"]
    amount = sum(a.gross for a in active)
    obj.paid = sum(a.amount for a in obj.movements)
    obj.remaining = obj.net - obj.paid
    obj.gap = obj.claim.expected - amount if obj.claim.expected is not None else None
    issues = reviews.prioritize(
        reviews.review_rows(site, open_only=False).filter(line__claim=obj.claim)
    )
    return render(
        request,
        "ledger/line.html",
        {
            "title": obj.claim.token,
            "l": obj,
            "r": obj.run,
            "entries": entries,
            "amount": amount,
            "offsets": Line.objects.filter(site=site, prior__claim=obj.claim).select_related("run"),
            "issues": issues,
            "history": decisions(site, obj.claim_id),
            "cash_item": obj.remaining and obj.run.status != "void",
        },
    )


@require_GET
def bank(request):
    data = ui.period(request, "all", all_time=True)
    source = ui.filtered(queries.bank_entries(request.site), data, date="posted")
    match = request.GET.get("match", "")
    source = source.filter(voided=match == "void")
    if data["q"]:
        q = data["q"]
        source = source.filter(
            Q(payer__name__icontains=q) | Q(token__icontains=q) | Q(reference__icontains=q)
        )
    if match == "open":
        source = source.filter(~Q(applied=F("amount")))
    elif match == "matched":
        source = source.filter(applied=F("amount"))
    elif match == "partial":
        source = source.filter(~Q(applied=F("amount")) & ~Q(applied=0))
    elif match == "unmatched":
        source = source.filter(~Q(applied=F("amount")) & Q(applied=0))
    zero = Value(0, output_field=BigIntegerField())
    totals = source.select_related(None).aggregate(
        gross_total=Coalesce(Sum("amount"), zero, output_field=BigIntegerField()),
        applied_total=Coalesce(Sum("applied"), zero, output_field=BigIntegerField()),
        remaining_total=Coalesce(
            Sum(Abs(F("amount") - F("applied"))), zero, output_field=BigIntegerField()
        ),
    )
    current_page = ui.page(request, source)
    records = [queries.bank_state(c) for c in current_page.object_list]
    return render(
        request,
        "ledger/bank.html",
        dict(
            data,
            title="Bank matching",
            page=current_page,
            match=match,
            gross=totals["gross_total"],
            applied=totals["applied_total"],
            remaining=totals["remaining_total"],
            records=records,
        ),
    )


@require_GET
def credit(request, id):
    site = request.site
    obj = queries.bank_state(queries.bank_entries(site).get(pk=id))
    links = obj.allocations.select_related(
        "maker__user", "line__claim", "line__run", "reversal", "reverses"
    )
    lines = Line.objects.none()
    q = request.GET.get("q", "").strip()[:32]
    linked_ref = ledger.current_ref(obj.payer, obj.reference) if obj.reference else ""
    if obj.remaining and not obj.voided:
        direction = {"remaining_val__gt": 0} if obj.remaining > 0 else {"remaining_val__lt": 0}
        lines = (
            ledger.active_lines(site)
            .filter(run__payer=obj.payer)
            .annotate(remaining_val=F("net") - queries.line_paid_expr(site))
            .filter(**direction)
        )
        if q:
            lines = lines.filter(
                Q(claim__token__icontains=q) | Q(run__ref__icontains=q) | Q(token__icontains=q)
            )
        lines = lines.select_related("run", "claim")
        if linked_ref:
            lines = lines.annotate(
                sort_linked=Case(
                    When(run__ref=linked_ref, then=Value(0)),
                    default=Value(1),
                )
            ).order_by("sort_linked", "-run__received", "run__ref", "token", "pk")
        else:
            lines = lines.order_by("-run__received", "run__ref", "token", "pk")
    current_page = ui.page(request, lines, 10)
    for line in current_page.object_list:
        line.remaining = line.remaining_val
        line.linked = linked_ref == line.run.ref
        line.suggested = min(abs(line.remaining), abs(obj.remaining)) * (
            1 if line.remaining > 0 else -1
        )
    return render(
        request,
        "ledger/credit.html",
        {
            "title": obj.token,
            "c": obj,
            "page": current_page,
            "q": q,
            "links": links,
            "issues": reviews.review_rows(site).filter(credit=obj),
            "decisions": decisions(site, id),
        },
    )


@command
def match(request, id, line_id):
    fields = request.POST
    if fields.get("checked") != "yes":
        raise Invalid("Check the transfer evidence before confirming a match.")
    ledger.allocate(
        request.actor,
        id,
        line_id,
        money(fields.get("amount"), signed=True),
        fields.get("evidence"),
        fields.get("credit_version"),
        fields.get("run_version"),
    )
    messages.success(request, "Allocation confirmed. Cash balances have been recalculated.")
    return redirect("credit", id)


@require_GET
def close(request, id):
    run = queries.run_summary(request.site, id)
    snapshot = issue = None
    try:
        snapshot = queries.close_evidence(request.site, run)
    except Invalid as e:
        issue = str(e)
    prior = decisions(request.site, id).filter(kind="close", state="pending").first()
    if prior:
        return redirect("approval", prior.pk)
    return render(
        request,
        "ledger/close.html",
        {
            "title": "Review close",
            "r": run,
            "snapshot": snapshot,
            "period_queue": queries.period_queue(request.site, run.payer, snapshot["coverage"])
            if snapshot
            else None,
            "problem": issue,
            "signature": digest(snapshot),
        },
    )


@command
def submit_close(request, id):
    obj = Run.objects.get(site=request.site, pk=id)
    snapshot = queries.close_evidence(request.site, obj)
    if request.POST.get("signature") != digest(snapshot):
        raise Conflict("The figures or handoff changed. Review the updated close sheet.")
    approval_item = approval.propose_close(request.actor, obj, request.POST, snapshot=snapshot)
    messages.success(request, "Ready for review by an independent finance lead.")
    return redirect("approval", approval_item.pk)


@command
def query(request, id):
    require(request.actor, BILLING)
    line = ledger.active_lines(request.site).select_related("run").get(pk=id)
    current(line.run, request.POST.get("version", ""))
    proof = token(request.POST.get("evidence"))
    queries_for_line = Issue.objects.filter(site=request.site, kind="query", line=line)
    if queries_for_line.filter(opening_reference="").exists():
        raise Conflict(
            "A legacy query on this line has no verified original reference. "
            "Ask the custodian to reconcile it against the payer register first."
        )
    if queries_for_line.filter(opening_reference=proof).exists():
        raise Conflict("This query was already recorded.")
    obj = reviews.create_issue(
        request.actor, "query", None, line=line, action="verify", evidence=proof
    )
    ledger.touch(request.actor, line.run, "New payer query attached.")
    messages.success(request, "Query opened. Verify its governing deadline today.")
    return redirect("exception", obj.pk)
