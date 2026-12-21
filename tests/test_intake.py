import csv
import io

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from freezegun import freeze_time

from desk.exports import clean
from desk.models import Audit, Run
from desk.services import intake
from desk.services.base import Conflict, Invalid

from .conftest import document, row, signed_in


@pytest.mark.parametrize(
    ("raw", "amount"),
    [("0", 0), ("0.01", 1), ("700.50", 70050), ("-600", -60000), ("99999999999.99", 9999999999999)],
)
def test_exact_paise(raw, amount):
    assert intake.money(raw, signed=True) == amount


@pytest.mark.parametrize(
    "raw",
    [
        "",
        None,
        "+100",
        "1.245",
        "1e3",
        "1,000",
        "1.",
        "00.07",
        "100000000000",
        "₹7",
        "Infinity",
        "NaN",
        " -91",
        "-0.01",
        "0x00",
    ],
)
def test_invalid_money(raw):
    with pytest.raises(Invalid):
        intake.money(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "=SUM(A1)",
        "@A1",
        "a-2",
        "A-99887766-55",
        "1234567890",
        "Name Here",
        "ABC-ABC",
        "ई-1",
        "ABC-1\n",
        "ABC-1,",
        "REF-999999999",
        "0001",
        None,
    ],
)
def test_opaque_tokens(raw):
    with pytest.raises(Invalid):
        intake.token(raw)


@pytest.mark.parametrize(
    "key,value",
    [
        ("expected", ""),
        ("evidence", ""),
        ("basis", "unknown"),
        ("basis", "adjusted"),
        ("tax", "31000"),
        ("net", "26999.99"),
        ("prior_line", "AD-9"),
        ("adjustment_type", "offset"),
        ("reason", "comment"),
        ("kind", "supplement"),
        ("kind", "denied"),
    ],
)
def test_line_invariants(key, value):
    with pytest.raises(Invalid):
        intake.validate_line({**row(), key: value})


def file_of(rows=None, header=intake.ADVICE_HEADER, name="safe.csv"):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    for r in rows or [row()]:
        writer.writerow([r.get(k, "") for k in header])
    return SimpleUploadedFile(name, buf.getvalue().encode(), content_type="text/csv")


def test_oversize_instructions_preserve_a_whole_advice():
    with pytest.raises(Invalid, match="Do not split"):
        intake.read_csv(file_of([row()] * 101), "advice")
    with pytest.raises(Invalid, match="manual review"):
        intake.read_csv(SimpleUploadedFile("large.csv", b"a" * 262145), "advice")
    with pytest.raises(Invalid, match="independently checked"):
        intake.read_csv(file_of([{}] * 101, header=intake.BANK_HEADER), "bank")


def test_unsafe_files():
    assert len(intake.read_csv(file_of(), "advice")) == 1
    for file in (
        file_of(header=(*intake.ADVICE_HEADER, "other")),
        file_of(name="data.pdf"),
        file_of([row()] * 101),
        SimpleUploadedFile("a.csv", b"\x00\x01"),
        SimpleUploadedFile("b.csv", b"\xff\xfe"),
        SimpleUploadedFile("data.csv", b"a" * 262145),
    ):
        with pytest.raises(Invalid):
            intake.read_csv(file, "advice")


def test_invalid_upload_does_not_echo_or_partially_commit(desk):
    d = desk
    rows = [row(), row("2", claim="PRIVATE REJECTED")]
    info, _ = document(d, rows=rows)
    data = {**info, "batch": file_of(rows), "mode": "file", "acting_as": d.billing.id}
    c = signed_in(d.billing)
    response = c.post("/settlements/new/", data)
    assert response.status_code == 422
    assert b"Row 3" in response.content and b"PRIVATE REJECTED" not in response.content
    assert c.post(
        "/settlements/new/", {**data, "batch": SimpleUploadedFile("a.csv", b"A" * 400000)}
    ).status_code in (400, 422)
    from desk.services.base import workspace

    with workspace(d.site):
        assert not Run.objects.exists()
        assert not Audit.objects.filter(data__icontains="PRIVATE REJECTED").exists()


def test_csv_and_duplicate_and_full_batch(current):
    d = current
    rows = [row(str(i)) for i in range(1, 101)]
    fields, _ = document(d, rows=rows)
    csv_rows = intake.read_csv(file_of(rows), "advice")
    doc = intake.make_preview(d.billing, "advice", fields, csv_rows)
    assert len(doc["rows"]) == 100 and doc["net"] == 270000000
    with pytest.raises(Invalid, match="repeated"):
        intake.make_preview(d.billing, "advice", fields, [*rows[:-1], rows[0]])
    for change in ({"gross": "0"}, {"count": "2"}, {"net": "1.00"}, {"received": "2000-01-01"}):
        with pytest.raises(Invalid):
            intake.make_preview(d.billing, "advice", {**fields, **change}, csv_rows)


def test_preview_expiry_actor_and_tampering(current):
    d = current
    doc = intake.make_preview(d.billing, "advice", *document(d))
    value = intake.sign_preview(d.billing, doc)
    assert intake.open_preview(d.billing, value) == doc
    with pytest.raises(Conflict):
        intake.open_preview(d.accounts, value)
    with pytest.raises(Conflict):
        intake.open_preview(d.billing, value + "A")
    with freeze_time(timezone.now() + timezone.timedelta(minutes=11)), pytest.raises(Conflict):
        intake.open_preview(d.billing, value)


@pytest.mark.parametrize("x", ["@USER", "=2+2", "-SUM(B1)", " +1", "\t=1", "\r@A2"])
def test_formula_neutralization(x):
    assert clean(x).startswith("'")
