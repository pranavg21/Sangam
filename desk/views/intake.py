import csv
import secrets

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from desk import ui
from desk.commands import command
from desk.models import Claim, Line
from desk.services import intake, ledger
from desk.services.base import ACCOUNTS, BILLING, Invalid, audit, require
from desk.views.errors import error


def fictional(kind, code):
    today = timezone.localdate().isoformat()
    if kind == "advice":
        rows = [
            [
                "L-01",
                "CASE-" + code + "A",
                "initial",
                "24000",
                "contract",
                "DOC-" + code,
                "22000",
                "2000",
                "0",
                "none",
                "",
                "",
                "20000",
                "short",
            ],
            [
                "L-02",
                "CASE-" + code + "B",
                "initial",
                "16000",
                "tariff",
                "REF-" + code,
                "16000",
                "0",
                "0",
                "none",
                "",
                "",
                "16000",
                "none",
            ],
        ]
    else:
        rows = [
            ["TXN-" + code + "A", today, today, "20000", "ADV-" + code],
            ["TXN-" + code + "B", today, today, "16000", "ADV-" + code],
        ]
    return [dict(zip(intake.HEADERS[kind], row, strict=True)) for row in rows]


@require_GET
def sample(request, kind):
    if kind not in intake.HEADERS:
        raise Http404
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="sangam-{kind}.csv"'
    writer = csv.DictWriter(response, fieldnames=intake.HEADERS[kind])
    writer.writeheader()
    code = request.GET.get("sample", "")
    if settings.DEMO and len(code) == 5 and code.isascii() and code.isdigit():
        writer.writerows(fictional(kind, code))
    return response


@require_http_methods(["GET", "POST"])
def intake_form(request, kind):
    require(request.actor, BILLING if kind == "advice" else ACCOUNTS)
    if request.method == "POST":
        try:
            mode = intake.choice(request.POST.get("mode"), ("file", "manual"), "entry method")
            if mode == "file":
                if not request.FILES:
                    raise Invalid("Select a single UTF-8 CSV. " + str(intake.oversized(kind)))
                if set(request.FILES) != {"batch"} or len(request.FILES.getlist("batch")) != 1:
                    raise Invalid("Select a single CSV extract from the approved template.")
                rows = intake.read_csv(request.FILES.get("batch"), kind)
            else:
                n = intake.count(request.POST.get("size"), limit=10)
                if request.FILES:
                    raise Invalid("Switch to CSV upload to import a file.")
                rows = [
                    {key: request.POST.get(f"r{index}_{key}", "") for key in intake.HEADERS[kind]}
                    for index in range(n)
                ]
            checked = intake.make_preview(request.actor, kind, request.POST, rows)
            payer = intake.verify_sources(request.site, checked)
            return render(
                request,
                "intake/preview.html",
                {
                    "title": "Review import",
                    "batch": checked,
                    "kind": kind,
                    "payer": payer,
                    "signed": intake.sign_preview(request.actor, checked),
                },
            )
        except Invalid as exc:
            audit(
                request.actor,
                "import.rejected",
                request.site,
                "Rejected an invalid import.",
                {"kind": kind},
            )
            return error(request, 422, "Check the import", str(exc))
    options = ui.payers(request.site)
    mode = "file" if request.GET.get("mode") == "file" else "manual"
    draft = {}
    size = intake.count(request.GET.get("rows", "1"), limit=10)
    code = ""
    rows = [{} for i in range(size)]
    if settings.DEMO and request.GET.get("example"):
        code = request.GET["example"]
        if not (code.isascii() and code.isdigit() and len(code) == 5):
            code = str(10000 + secrets.randbelow(90000))
        rows = fictional(kind, code)
        draft = {
            "count": 2,
            "net": "36000",
            "gross": "38000",
            "ref": "ADV-" + code,
            "source": ("SRC-" if kind == "advice" else "STMT-") + code,
            "payer": options.get(code="PRM"),
        }
    elif request.GET.get("payer"):
        draft["payer"] = options.get(id=intake.as_uuid(request.GET["payer"]))
    return render(
        request,
        "intake/form.html",
        {
            "title": "New settlement" if kind == "advice" else "Add bank entries",
            "mode": mode,
            "kind": kind,
            "rows": rows,
            "draft": draft,
            "code": code,
            "payers": options,
            "reasons": Line.Reason.choices,
            "bases": [c for c in Claim.Basis.choices if c[0] != "adjusted"],
            "adjustments": Line.Adjust.choices,
            "headers": intake.HEADERS[kind],
        },
    )


@command
def confirm(request):
    doc = intake.open_preview(request.actor, request.POST.get("preview", ""))
    if request.POST.get("checked") != "yes":
        raise Invalid("Confirm that the entries agree with the source before posting.")
    record = ledger.post(request.actor, doc)
    if doc["kind"] == "bank":
        messages.success(
            request, f"Saved {doc['count']} bank entries. Verify references before matching."
        )
        if doc["count"] == 1:
            return redirect("credit", record.pk)
        return redirect("bank")
    messages.success(
        request,
        f"Settlement {record.ref} posted. Review cash allocations and outstanding questions.",
    )
    return redirect("run", record.pk)
