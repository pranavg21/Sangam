"""Exercise the exact practice files shipped to a new hospital operator."""

from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile

from desk.models import Credit, Issue
from desk.services import intake, ledger

from .conftest import match

FILES = Path(__file__).resolve().parents[1] / "examples"


def test_practice_imports_and_split_match(current):
    d = current
    for kind in ("advice", "bank"):
        name = kind + ".csv"
        rows = intake.read_csv(SimpleUploadedFile(name, (FILES / name).read_bytes()), kind)
        fields = dict(payer=str(d.payer.pk), count="2", net="36000", source="BNK-81624")
        if kind == "advice":
            fields.update(
                gross="38000",
                source="DOC-81624",
                ref="ADV-81624",
                decision="2026-10-01",
                received="2026-10-02",
            )
        batch = intake.make_preview(d.lead, kind, fields, rows)
        result = ledger.post(d.lead, batch)
        if kind == "advice":
            lines = list(result.lines.order_by("token"))
    first, second = Credit.objects.order_by("token")
    match(d, first, lines[0], 1700000)
    match(d, second, lines[0], 300000)
    match(d, second, lines[1], 1600000)
    open_items = Issue.objects.exclude(state="resolved").order_by("kind")
    assert sorted(open_items.values_list("amount", flat=True)) == [200000, 200000]
    assert open_items.get(kind="allowance").amount == 200000
    assert (
        ledger.coverage(
            d.lead,
            dict(
                payer=d.payer.pk,
                start="2026-10-02",
                end="2026-10-02",
                line_count="2",
                advice_total="36000",
                credit_count="2",
                cash_total="36000",
                evidence="CTL-81624",
            ),
        ).line_count
        == 2
    )
