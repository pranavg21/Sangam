from io import BytesIO

import pytest
from pypdf import PdfReader

from desk.exports import close_pdf
from desk.management.commands.custody import label
from desk.models import Audit, Close
from desk.services import approval
from desk.services.base import Invalid, workspace

from .conftest import advice, cover, row, using_app


def approved(d, lines):
    run = advice(d, rows=lines)
    cover(d)
    req = approval.propose_close(d.billing, run, {"version": run.version, "verified": "yes"})
    approval.decide(d.boss, req, "approve")
    return Close.objects.select_related("approval__maker__user", "approval__reviewer__user").get(
        run=run
    )


def test_mixed_script_names_are_preserved_on_every_page(sites, tmp_path):
    d = sites[0]
    with workspace(d.site, write=True):
        d.site.name = label("Synthetic कमल")
        d.site.save(update_fields=["name"])
        d.payer.name = label("उदय")
        d.payer.save(update_fields=["name"])
        for member, name in [(d.billing, "अजय महल"), (d.boss, "नमन कमल"), (d.lead, "वित्त पुणे")]:
            member.user.first_name, member.user.last_name = label(name).split()
            member.user.save(update_fields=["first_name", "last_name"])
    with using_app(), workspace(d.site, write=True):
        result = close_pdf(d.lead, approved(d, [row(str(i)) for i in range(1, 9)]))
    (tmp_path / "verified-names.pdf").write_bytes(result.content)
    pdf = PdfReader(BytesIO(result.content))
    assert len(pdf.pages) > 1
    pages = [page.get_contents().get_data() for page in pdf.pages]
    for page in pages:
        assert "वित्त पुणे".encode("utf-16-be").hex().encode("ascii") in page.lower()
    full = b" ".join(pages).lower()
    for text in ("Synthetic कमल", "उदय", "अजय महल", "नमन कमल"):
        assert text.encode("utf-16-be").hex().encode("ascii") in full
    assert "Devanagari" in str(
        [
            font.get_object().get("/BaseFont")
            for page in pdf.pages
            for font in page["/Resources"]["/Font"].get_object().values()
        ]
    )


def test_missing_script_never_produces_an_incomplete_copy(sites):
    d = sites[0]
    with workspace(d.site, write=True):
        d.site.name = label("医院")
        d.site.save(update_fields=["name"])
        d.billing.site = d.site
        d.boss.site = d.site
    with using_app(), workspace(d.site, write=True):
        close = approved(d, [row()])
        with pytest.raises(Invalid, match="No PDF"):
            close_pdf(d.boss, close)
        assert not Audit.objects.filter(site=d.site, kind="export.close").exists()


def test_maximum_rupee_value_stays_on_one_line(current, tmp_path):
    d = current
    maximum = "99999999999.99"
    lines = [row(expected=maximum, gross=maximum, tax="0.01", net="99999999999.98")]
    result = close_pdf(d.boss, approved(d, lines))
    (tmp_path / "verified-amounts.pdf").write_bytes(result.content)
    pdf = PdfReader(BytesIO(result.content))
    body = " ".join(page.extract_text() for page in pdf.pages)
    assert body.count("₹99,99,99,99,999.99") >= 3
    assert body.count("₹99,99,99,99,999.98") >= 3
    assert "₹0.01" in body
