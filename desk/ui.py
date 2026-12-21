from datetime import timedelta

from django.conf import settings
from django.core.paginator import Paginator
from django.utils import timezone

from desk.models import Approval, Issue, Payer
from desk.services.base import ACCOUNTS, BILLING, FINANCE, Invalid, active_members
from desk.services.intake import as_uuid, day

SECTIONS = {
    "settlements": {"settlements", "run", "line", "close", "advice", "close-copy"},
    "bank": {"bank", "credit", "bank-intake", "match"},
    "exceptions": {"exceptions", "exception"},
    "approvals": {"approvals", "approval"},
    "reports": {"reports", "coverage", "handoff"},
    "rules": {"rules", "rule-new", "rule"},
    "team": {"team", "member"},
    "activity": {"activity"},
}


def context(request):
    data = {"demo": settings.DEMO, "today": timezone.localdate(), "production": settings.PRODUCTION}
    if not hasattr(request, "actor") or getattr(request, "no_context", False):
        return data
    name = request.resolver_match.url_name
    actor = request.actor
    same = (
        active_members()
        .filter(user=request.user, site__organisation__synthetic=settings.DEMO)
        .select_related(None)
        .select_related("site")
        .only("role", "site__name", "site__city")
        .order_by("site__name")
    )
    data.update(
        actor=actor,
        site=request.site,
        fresh=request.fresh,
        finance=actor.role == FINANCE,
        accounts=actor.role in (FINANCE, ACCOUNTS),
        billing=actor.role in (FINANCE, BILLING),
        writable=actor.role != "auditor" and not request.site.frozen,
        sites=same,
        demo_users=active_members()
        .filter(site=request.site, user__username__startswith="demo.")
        .select_related(None)
        .select_related("user")
        .only("role", "user__username", "user__first_name", "user__last_name")
        .order_by("user__first_name")
        if settings.DEMO
        else [],
        section=next((k for k, v in SECTIONS.items() if name in v), name),
        open_count=Issue.objects.filter(site=request.site).exclude(state="resolved").count(),
        pending_count=Approval.objects.filter(site=request.site, state="pending")
        .exclude(kind__in=[] if actor.role == FINANCE else ["access"])
        .count(),
    )
    return data


def page(request, objects, limit=15):
    return Paginator(objects, limit).get_page(request.GET.get("page", "1"))


def payers(site):
    return Payer.objects.filter(site=site, enabled=True).order_by("name")


def period(request, default="30", *, all_time=False, fields=None):
    args = request.GET if fields is None else fields
    key = args.get("period", default)
    today = timezone.localdate()
    if key == "custom":
        start, end = day(args.get("from"), "start"), day(args.get("to"), "end")
        if start > end or (end - start).days > 92:
            raise Invalid("Choose an ordered period of at most 93 days.")
        label = f"{start:%d %b} – {end:%d %b}"
    elif key == "all" and all_time:
        start = end = None
        label = "All dates"
    else:
        if key not in ("7", "30", "90"):
            raise Invalid("Choose one of the displayed reporting periods.")
        end = today
        start = today - timedelta(days=int(key) - 1)
        label = f"Last {key} days"
    active = None
    options = payers(request.site)
    if args.get("payer"):
        active = options.get(pk=as_uuid(args.get("payer")))
    q = args.get("q", "").strip()[:50]
    return {
        "period": key,
        "start": start,
        "end": end,
        "period_label": label,
        "active_payer": active,
        "payers": options,
        "q": q,
        "all_time": all_time,
    }


def filtered(query, data, *, date="received", payer="payer"):
    if data["active_payer"]:
        query = query.filter(**{payer: data["active_payer"]})
    if data["start"]:
        query = query.filter(**{date + "__range": (data["start"], data["end"])})
    return query
