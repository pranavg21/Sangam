from datetime import timedelta

from django.db.models import Q
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from desk import charts, ui
from desk.models import Audit, Coverage, Credit, Line, Run
from desk.queries import (
    cash_summaries,
    day_totals,
    period_figures,
    totals,
)
from desk.services import ledger
from desk.services.reviews import card_reviews, review_rows


def movement_card(title, icon, key, amount, previous, rows, link):
    change = (amount - previous) * 100 / abs(previous) if previous else None
    return {
        "title": title,
        "icon": icon,
        "key": key,
        "value": amount,
        "link": link,
        "trend": "down" if change and change < 0 else "up",
        "change": f"{abs(change):.1f}%" if change is not None else None,
        "spark": charts.sparkline([r[key] for r in rows]),
    }


def coverage_states(site, payers):
    payers = list(payers)
    latest = (
        Coverage.objects.filter(site=site, payer_id__in=[p.pk for p in payers])
        .order_by("payer_id", "-end", "-created", "-pk")
        .distinct("payer_id")
        .only("payer_id", "start", "end", "fingerprint")
    )
    by_payer = {item.payer_id: item for item in latest}
    controls = ledger.period_controls(site, {x.payer_id: (x.start, x.end) for x in latest})
    today = timezone.localdate()
    results = []
    for payer in payers:
        item = by_payer.get(payer.pk)
        if not item:
            state = "Unchecked"
        elif item.fingerprint != controls[payer.pk]["fingerprint"]:
            state = "Changed"
        else:
            state = "Current" if item.end >= today else "Check today"
        results.append({"payer": payer, "item": item, "ok": state == "Current", "state": state})
    return results


@require_GET
def overview(request):
    scope = ui.period(request)
    site = request.site
    start, end, payer = (scope[k] for k in ("start", "end", "active_payer"))
    span = end - start + timedelta(days=1)
    history = day_totals(site, start - span, end, payer)
    daily = history[span.days :]
    old = totals(history[: span.days])
    total = totals(daily)
    run_qs = ui.filtered(
        Run.objects.filter(site=site).select_related("payer").exclude(status="void"), scope
    )
    run_count = run_qs.count()
    recent = cash_summaries(site, run_qs[:5])
    figures = period_figures(site, start, end, payer)
    cards = [
        movement_card(
            "Net advised",
            "receipt-indian-rupee",
            "advised",
            total["advised"],
            old["advised"],
            daily,
            "settlements",
        ),
        movement_card(
            "Bank receipts", "landmark", "cash", total["cash"], old["cash"], daily, "bank"
        ),
        {
            "title": "Cash outstanding",
            "icon": "clock-3",
            "key": "outstanding",
            "value": figures["outstanding"],
            "link": "settlements",
            "quantity": figures["partial_count"] + figures["unmatched_count"],
            "unit": "advice line",
        },
        {
            "title": "Unallocated cash",
            "icon": "arrow-left-right",
            "key": "unapplied",
            "value": figures["unallocated"],
            "link": "bank",
            "quantity": figures["unallocated_count"],
            "unit": "bank entry",
        },
    ]
    chart_type = "weekly" if request.GET.get("chart") == "weekly" else "daily"
    chart = charts.movement(daily, chart_type == "weekly")
    counts = [figures["matched_count"], figures["partial_count"], figures["unmatched_count"]]
    ring = charts.ring(counts)
    items = review_rows(site)
    if payer:
        items = items.filter(Q(line__run__payer=payer) | Q(credit__payer=payer))
    urgent = card_reviews(items, 4)
    health = coverage_states(site, [payer] if payer else scope["payers"])
    last = Audit.objects.filter(site=site, kind__in=["bank.imported", "run.imported"]).first()
    return render(
        request,
        "overview.html",
        dict(
            scope,
            title="Overview",
            cards=cards,
            chart=chart,
            chart_type=chart_type,
            ring=ring,
            total=total,
            health=health,
            unchecked=sum(not h["ok"] for h in health),
            last=last,
            records=recent,
            run_count=run_count,
            queue=urgent,
        ),
    )


@require_GET
def search(request):
    q = request.GET.get("q", "").strip()[:40]
    ctx = {"title": "Search", "q": q}
    if q:
        rt = (
            Run.objects.filter(site=request.site)
            .filter(Q(ref__icontains=q) | Q(payer__name__icontains=q) | Q(source__icontains=q))
            .select_related("payer")[:20]
        )
        lines = (
            Line.objects.filter(site=request.site)
            .filter(Q(claim__token__icontains=q) | Q(token__icontains=q))
            .select_related("run", "claim", "run__payer")
            .order_by("-created")[:20]
        )
        bank = (
            Credit.objects.filter(site=request.site)
            .filter(Q(token__icontains=q) | Q(reference__icontains=q) | Q(source__icontains=q))
            .select_related("payer")[:20]
        )
        ctx.update(results=rt, lines=lines, bank_results=bank)
    return render(request, "search.html", ctx)


@require_GET
def guide(request):
    run = (
        Run.objects.filter(site=request.site, ref="ADV-2048").first()
        if request.site.organisation.synthetic
        else None
    )
    return render(request, "guide.html", {"title": "Help & demo", "sample": run})
