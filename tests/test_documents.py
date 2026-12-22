from io import BytesIO

import pypdfium2 as pdfium
import pytest
from pypdf import PdfReader

from desk import close_document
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
        close = approved(d, [row(str(i)) for i in range(1, 9)])
        result = close_pdf(d.lead, close)
    (tmp_path / "verified-names.pdf").write_bytes(result.content)
    pdf = PdfReader(BytesIO(result.content))
    assert len(pdf.pages) > 1
    # Exercise selection/copy in a second PDF engine. A shaped cluster may use
    # ActualText while a neighbouring character uses a font Unicode mapping.
    with pdfium.PdfDocument(result.content) as document:
        pages = [page.get_textpage().get_text_bounded() for page in document]
    assert len(pages) == len(pdf.pages)
    for number, page in enumerate(pages, 1):
        assert "वित्त पुणे" in page
        assert close.digest in page and result["X-Export-ID"] in page
        assert f"Page {number} / {len(pages)}" in page
        assert f"{close.snapshot['advice']} / APPROVED CLOSE" in page
    full = " ".join(pages)
    for text in ("Synthetic कमल", "उदय", "अजय महल", "नमन कमल"):
        assert text in full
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


def test_long_labels_and_references_stay_inside_the_page(sites, tmp_path):
    d = sites[0]
    with workspace(d.site, write=True):
        d.site.name = label("W" * 60)
        d.site.save(update_fields=["name"])
        d.boss.user.first_name = label("M" * 60)
        d.boss.user.save(update_fields=["first_name"])
    longest = "WWWWW-WWWWWWW1-WWWWWWW2-WWWWWWW3"
    with using_app(), workspace(d.site, write=True):
        close = approved(d, [row(claim=longest, evidence=longest)])
        result = close_pdf(d.boss, close)
    (tmp_path / "verified-long.pdf").write_bytes(result.content)
    with pdfium.PdfDocument(result.content) as doc:
        pages = []
        for page in doc:
            text = page.get_textpage()
            pages.append(text.get_text_bounded())
            for index in range(text.count_chars()):
                left, bottom, right, top = text.get_charbox(index)
                if right > left and top > bottom:
                    assert 38 < left < right < page.get_width() - 38
                    assert 10 < bottom < top < page.get_height() - 10
    compact = "".join("".join(pages).split())
    assert longest in compact and "M" * 60 in compact and "W" * 60 in compact


@pytest.mark.parametrize("failure", ["warning", "error"])
def test_renderer_failure_is_private_and_does_not_issue_a_copy(
    current, monkeypatch, caplog, failure
):
    d = current
    close = approved(d, [row()])

    def unavailable(*args, **kwargs):
        if failure == "error":
            raise OSError("private-path-from-renderer")
        return b"incomplete", ["private-path-from-renderer"]

    monkeypatch.setattr(close_document.typst, "compile_with_warnings", unavailable)
    with pytest.raises(Invalid, match="No PDF was issued") as exc:
        close_pdf(d.boss, close)
    assert "private-path-from-renderer" not in str(exc.value) + caplog.text
    assert not Audit.objects.filter(site=d.site, kind="export.close").exists()


def test_typesetting_characters_survive_as_plain_text(current):
    d = current
    close = approved(d, [row()])
    # A historical label should remain literal even if current custody entry
    # rules would not permit a new record with these punctuation characters.
    close.snapshot["site"] = "Hospital #text[Example] & Branch"
    payload = close_document.render_close(close, d.boss, close.pk, close.created)
    with pdfium.PdfDocument(payload) as pdf:
        assert close.snapshot["site"] in pdf[0].get_textpage().get_text_bounded()


def test_full_advice_keeps_each_line_and_evidence_across_pages(current):
    d = current
    rows = [row(f"{i:03d}") for i in range(1, 101)]
    close = approved(d, rows)
    result = close_pdf(d.boss, close)
    with pdfium.PdfDocument(result.content) as doc:
        pages = [p.get_textpage().get_text_bounded() for p in doc]
    text = "\n".join(pages)
    assert len(pages) > 3
    assert all(result["X-Export-ID"] in p and close.digest in p for p in pages)
    for line in rows:
        assert text.count(f"{line['claim']} / {line['line']}") >= 1
        assert line["evidence"] in text
    assert "The hospital sends any response" in pages[-1]
