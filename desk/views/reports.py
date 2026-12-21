from django.contrib import messages
from django.core.paginator import Paginator
from django.db import connection
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from desk import queries, ui
from desk.commands import command, sensitive
from desk.exports import amt, check_export_limit, check_row_limit, close_pdf, sheet
from desk.models import Allocation, Audit, Close, Coverage, Issue, Line
from desk.services import ledger, reviews
from desk.services.base import Conflict, Invalid, audit, digest, require
from desk.views.overview import coverage_states


def report_figures(site, data):
    return queries.period_figures(site, data["start"], data["end"], data["active_payer"])


def worklist_summary(site):
    ranked = reviews.rank_reviews(
        Issue.objects.filter(site=site).exclude(state=Issue.State.RESOLVED)
    )
    inner_sql, params = (
        ranked.order_by().values("id", "version", "sort_order").query.sql_with_params()
    )
    with connection.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*), "
            "COUNT(*) FILTER (WHERE sort_order <= 2), "
            "COALESCE(SUM(version), 0), "
            "COALESCE(SUM(sort_order), 0), "
            "COALESCE(BIT_XOR(('x' || substr(md5(id::text || ':' || version || ':' || sort_order), 1, 16))::bit(64)::bigint), 0) "
            f"FROM ({inner_sql}) q",
            params,
        )
        total, due_now, version_sum, order_sum, xor_hash = (int(v) for v in cur.fetchone())
    signature = digest([timezone.localdate(), total, version_sum, order_sum, xor_hash])
    return signature, total, due_now


@require_GET
def reports(request):
    data = ui.period(request)
    site = request.site
    days = queries.day_totals(site, data["start"], data["end"], data["active_payer"])
    figures = report_figures(site, data)
    closes = ui.filtered(
        Close.objects.filter(site=site).select_related("run__payer", "approval__reviewer__user"),
        data,
        date="run__received",
        payer="run__payer",
    )
    handoff = (
        Audit.objects.filter(site=site, kind="handoff.acknowledged")
        .select_related("actor__user")
        .first()
    )
    signature, queue_count, _ = worklist_summary(site)
    handoff_source = reviews.rank_reviews(reviews.review_rows(site))
    handoff_page = Paginator(handoff_source, 15).get_page(request.GET.get("handoff_page", "1"))
    handoff_page.object_list = reviews.prioritize(handoff_page.object_list)
    return render(
        request,
        "reports/index.html",
        dict(
            data,
            title="Reports",
            total=queries.totals(days),
            days=days,
            matched=figures["matched"],
            outstanding=figures["outstanding"],
            unallocated=figures["unallocated"],
            unknown=figures["unknown"],
            short=figures["short"],
            page=ui.page(request, closes, 8),
            handoff=handoff,
            signature=signature,
            queue=handoff_page,
            queue_count=queue_count,
            acknowledged=handoff and handoff.data.get("digest") == signature,
        ),
    )


@require_GET
def coverage(request):
    data = ui.period(request, "7")
    recent = Coverage.objects.filter(site=request.site).select_related("payer", "verifier__user")
    payer = data["active_payer"]
    options = [payer] if payer else data["payers"]
    if payer:
        recent = recent.filter(payer=payer)
    return render(
        request,
        "reports/coverage.html",
        dict(
            data,
            title="Source coverage",
            states=coverage_states(request.site, options),
            page=ui.page(request, recent, 10),
        ),
    )


@command
def check(request):
    item = ledger.coverage(request.actor, request.POST)
    messages.success(request, f"Source counts and totals agree for {item.payer.name}.")
    return redirect("coverage")


@command
def acknowledge(request):
    require(request.actor)
    fp, open_count, due_now = worklist_summary(request.site)
    if request.POST.get("signature") != fp:
        raise Conflict("Items changed since the list was opened. Review the new handoff.")
    if request.POST.get("checked") != "yes":
        raise Invalid("Check the owners, deputies and continuity copy before confirming.")
    audit(
        request.actor,
        "handoff.acknowledged",
        request.site,
        "Acknowledged the current site handoff.",
        {"digest": fp, "open": open_count, "due_now": due_now},
    )
    messages.success(request, "Handoff acknowledged for the current list.")
    return redirect("reports")


def action_rows(site):
    # The SQL order is stable, including ties. Stream only fields used on the
    # sheet so each page is independent of the size of the remaining queue.
    source = (
        Issue.objects.filter(site=site)
        .exclude(state="resolved")
        .select_related(
            "owner__user", "deputy__user", "line__run__payer", "line__claim", "credit__payer"
        )
        .only(
            "pk",
            "kind",
            "state",
            "amount",
            "action",
            "due",
            "next_date",
            "evidence",
            "opening_reference",
            "version",
            "owner__user__first_name",
            "owner__user__last_name",
            "owner__user__username",
            "deputy__user__first_name",
            "deputy__user__last_name",
            "deputy__user__username",
            "line__run__payer__name",
            "line__run__payer__code",
            "line__run__ref",
            "line__token",
            "line__claim__token",
            "credit__token",
            "credit__payer__name",
            "credit__payer__code",
            "credit__posted",
        )
    )
    today = timezone.localdate()
    for item in reviews.rank_reviews(source).iterator(chunk_size=400):
        yield [
            item.reference,
            item.payer.name,
            item.get_kind_display(),
            item.get_state_display(),
            amt(item.amount),
            item.owner.name,
            item.deputy.name,
            reviews.ACTIONS.get(item.action, "Review"),
            item.next_date,
            timezone.localtime(item.due).isoformat() if item.due else "",
            reviews.urgency(item, today)[1],
            item.evidence,
            item.payer.code,
            item.pk,
            item.version,
            item.line.run.ref if item.line_id else "",
            item.line.token if item.line_id else "",
            item.opening_reference,
            item.credit.posted if item.credit_id else "",
            item.owner_id,
            item.deputy_id,
        ]


@require_POST
@sensitive
def download(request, kind):
    site = request.site
    check_export_limit(request.actor)
    data = ui.period(request, fields=request.POST)
    if kind == "actions":
        fp, open_count, _ = worklist_summary(site)
        return sheet(
            request.actor,
            "actions",
            [
                "case_or_credit",
                "payer",
                "question",
                "state",
                "amount_inr",
                "owner",
                "deputy",
                "action",
                "next_review",
                "cutoff_ist",
                "priority",
                "evidence",
                "payer_code",
                "issue_id",
                "issue_version",
                "advice",
                "line",
                "opening_reference",
                "posted",
                "owner_id",
                "deputy_id",
            ],
            action_rows(site),
            {"digest": fp, "scope": "all_open"},
            count=open_count,
        )
    if kind == "advice":
        line_count = ui.filtered(
            Line.objects.filter(site=site).exclude(run__status="void"),
            data,
            date="run__received",
            payer="run__payer",
        ).count()
        check_row_limit(line_count)
        runs = queries.summarize_many(
            site, ui.filtered(queries.runs(site).exclude(status="void"), data)
        )
        header = [
            "payer",
            "advice",
            "received",
            "line",
            "case",
            "kind",
            "expected_inr",
            "basis",
            "gross_inr",
            "tax_inr",
            "adjustment_inr",
            "net_inr",
            "allocated_inr",
            "unpaid_inr",
            "status",
            "payer_code",
            "claim_proof",
            "line_proof",
            "adjustment_type",
            "prior_advice",
            "prior_line",
        ]
        rows = [
            [
                r.payer.name,
                r.ref,
                r.received,
                line.token,
                line.claim.token,
                line.kind,
                amt(line.claim.expected) if line.kind == "initial" else None,
                line.claim.basis,
                amt(line.gross),
                amt(line.tax),
                amt(line.adjustment),
                amt(line.net),
                amt(line.paid),
                amt(line.remaining),
                r.get_status_display(),
                r.payer.code,
                line.claim.evidence,
                line.evidence,
                line.adjustment_type,
                line.prior.run.ref if line.prior_id else "",
                line.prior.token if line.prior_id else "",
            ]
            for r in runs
            for line in r.items
        ]
    elif kind == "cash":
        credit_qs = ui.filtered(
            queries.bank_entries(site).filter(voided=False), data, date="posted"
        )
        credit_count = credit_qs.count()
        check_row_limit(credit_count)
        credits = [queries.bank_state(c) for c in credit_qs]
        header = [
            "payer",
            "account",
            "bank_entry",
            "posted",
            "value_date",
            "reference",
            "amount_inr",
            "matched_inr",
            "unallocated_inr",
            "payer_code",
        ]
        rows = [
            [
                c.payer.name,
                site.account,
                c.token,
                c.posted,
                c.value_date,
                c.reference,
                amt(c.amount),
                amt(c.applied),
                amt(c.remaining),
                c.payer.code,
            ]
            for c in credits
        ]
    elif kind == "allocations":
        alloc_qs = (
            ui.filtered(
                Allocation.objects.filter(site=site),
                data,
                date="line__run__received",
                payer="line__run__payer",
            )
            .select_related("credit", "maker__user", "line__run__payer", "line__claim")
            .order_by(
                "-line__run__received",
                "-line__run__created",
                "line__token",
                "created",
                "pk",
            )
        )
        alloc_count = alloc_qs.count()
        check_row_limit(alloc_count)
        header = [
            "payer",
            "advice",
            "line",
            "case",
            "credit",
            "posted",
            "allocated_inr",
            "proof",
            "confirmed_by",
            "id",
            "reverses",
            "confirmed_ist",
            "payer_code",
            "advice_received",
            "advice_status",
            "credit_status",
        ]
        rows = [
            [
                a.line.run.payer.name,
                a.line.run.ref,
                a.line.token,
                a.line.claim.token,
                a.credit.token,
                a.credit.posted,
                amt(a.amount),
                a.evidence,
                a.maker.name,
                a.id,
                a.reverses_id,
                timezone.localtime(a.created).isoformat(),
                a.line.run.payer.code,
                a.line.run.received,
                a.line.run.status,
                "void" if a.credit.voided else "active",
            ]
            for a in alloc_qs
        ]
    else:
        raise Invalid("Unknown export.")
    return sheet(
        request.actor,
        kind,
        header,
        rows,
        {
            "from": str(data["start"]),
            "to": str(data["end"]),
            "payer": data["active_payer"].code if data["active_payer"] else "all",
        },
    )


@require_POST
@sensitive
def close_copy(request, id):
    check_export_limit(request.actor)
    close = Close.objects.select_related("approval__maker__user", "approval__reviewer__user").get(
        site=request.site, id=id
    )
    return close_pdf(request.actor, close, defer=True)
