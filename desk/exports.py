"""Named, bounded downloads. Reuse the signed snapshot rather than rebuilding past decisions."""

import csv
import hashlib
import io
import json
import tempfile
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from html import escape
from itertools import groupby, islice
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, HttpResponse
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    CondPageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from desk.models import Membership
from desk.services.base import Invalid, active_members, audit, require, workspace
from desk.templatetags.presentation import inr

for weight in ("Regular", "Bold"):
    pdfmetrics.registerFont(
        TTFont(weight, str(settings.BASE_DIR / "desk" / "fonts" / f"NotoSans-{weight}.ttf"))
    )
    pdfmetrics.registerFont(
        TTFont(
            "Deva" + weight,
            str(settings.BASE_DIR / "desk" / "fonts" / f"NotoSansDevanagari-{weight}.ttf"),
            shapable=True,
        )
    )


class ShapedParagraph(Paragraph):
    """Preserve the original text for PDF readers when glyph order changes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # HarfBuzz substitutes presentation glyphs during wrap. Capture the
        # logical order before that mutates the paragraph fragments.
        self.logical_text = self.getPlainText().encode("utf-16-be").hex()

    def draw(self):
        self.canv.addLiteral(f"/Span << /ActualText <FEFF{self.logical_text}> >> BDC")
        super().draw()
        self.canv.addLiteral("EMC")


def pdf_text(value, weight):
    value = unicodedata.normalize("NFC", str(value)).replace("−", "-")
    if value.isascii():
        return escape(value), False
    base = pdfmetrics.getFont(weight).face.charToGlyph
    devanagari = pdfmetrics.getFont("Deva" + weight).face.charToGlyph

    def font(char):
        code = ord(char)
        if 0x900 <= code <= 0x97F or code in (0x200C, 0x200D):
            if devanagari.get(code):
                return "Deva" + weight
        elif base.get(code) and not unicodedata.category(char).startswith("C"):
            return weight
        raise Invalid(
            "The signed sheet contains a character outside the embedded Latin and "
            "Devanagari fonts. Read the complete approved sheet in the browser. "
            "No PDF was issued."
        )

    spans = []
    shaped = False
    for face, chars in groupby(value, font):
        text = escape("".join(chars))
        if face != weight:
            shaped = True
            text = f'<font name="{face}">{text}</font>'
        spans.append(text)
    return "".join(spans), shaped


def attachment(blob, media, name):
    response = HttpResponse(blob, content_type=media)
    response["Content-Disposition"] = 'attachment; filename="sangam-' + name + '"'
    return response


def clean(value):
    if value is None:
        return ""
    if isinstance(value, (int, Decimal)):
        return str(value)
    s = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    if s.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + s
    return s


def amt(value):
    if value is not None:
        return Decimal(value).scaleb(-2)


EXPORT_LIMIT = 10_000


def check_export_limit(actor):
    from desk.models import Audit

    if (
        Audit.objects.filter(
            site=actor.site,
            kind__startswith="export.",
            actor=actor,
            created__gte=timezone.now() - timezone.timedelta(hours=1),
        ).count()
        >= 20
    ):
        import logging

        logging.getLogger("sangam").warning('{"event":"export_limit"}')
        raise Invalid(
            "Hourly export limit reached. Notify your finance lead if this was unexpected."
        )


@dataclass
class PreparedExport:
    """Build from one read snapshot. Commit a fresh authorization and audit before release."""

    actor: Membership
    kind: str
    count: int
    target: object
    extra: dict
    id: UUID = field(default_factory=uuid4)
    created: datetime = field(default_factory=timezone.now)
    response: HttpResponse | FileResponse | None = None

    def release(self):
        if self.response is None:
            raise RuntimeError("An incomplete download cannot be released.")
        try:
            with workspace(self.actor.site, write=True):
                actor = (
                    active_members()
                    .filter(
                        pk=self.actor.pk,
                        site=self.actor.site,
                        user_id=self.actor.user_id,
                        version=self.actor.version,
                    )
                    .first()
                )
                if not actor:
                    raise PermissionDenied
                require(actor)
                check_export_limit(actor)
                audit(
                    actor,
                    "export." + self.kind,
                    self.target,
                    "Authorized " + self.kind.replace("_", " ") + " for named finance use.",
                    {
                        **self.extra,
                        "export_id": str(self.id),
                        "count": self.count,
                        "recipient": self.actor.name,
                        "prepared": self.created.isoformat(),
                    },
                )
        except Exception:
            self.response.close()
            raise
        self.response["X-Export-ID"] = str(self.id)
        return self.response


def check_row_limit(count):
    if count > EXPORT_LIMIT:
        raise Invalid("Export up to 10,000 rows at a time. Select a smaller period or one payer.")


def csv_records(event, header, rows):
    # Emit a BOM on each independent sheet. Quoting and spreadsheet protection
    # are applied to every string, including recipient and site labels.
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow([*header, "site_id", "site", "prepared_for", "export_id", "exported_ist"])
    yield ("\ufeff" + buf.getvalue()).encode("utf-8")
    water = [
        str(event.actor.site_id),
        clean(event.actor.site.name),
        clean(event.actor.name),
        str(event.id),
        timezone.localtime(event.created).isoformat(timespec="seconds"),
    ]
    for row in rows:
        buf.seek(0)
        buf.truncate()
        writer.writerow([*(clean(v) for v in row), *water])
        yield buf.getvalue().encode("utf-8")


def action_archive(event, header, rows):
    """Write bounded parts without materializing the full queue or any persistent file."""
    spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
    parts = []
    remaining = event.count
    stream = iter(rows)
    try:
        with zipfile.ZipFile(
            spool, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as archive:
            while remaining:
                name = f"actions-{len(parts) + 1:04d}.csv"
                count = min(EXPORT_LIMIT, remaining)
                checksum = hashlib.sha256()
                with archive.open(name, "w") as out:
                    written = 0
                    for data in csv_records(event, header, islice(stream, count)):
                        out.write(data)
                        checksum.update(data)
                        written += 1
                if written != count + 1:
                    raise Invalid("The handoff is incomplete. Reopen Reports and try again.")
                parts.append({"file": name, "rows": count, "sha256": checksum.hexdigest()})
                remaining -= count
            if next(stream, None) is not None:
                raise Invalid("The handoff changed. Reopen Reports and try again.")
            archive.writestr(
                "manifest.json",
                json.dumps(
                    {
                        "format": 1,
                        "site_id": str(event.actor.site_id),
                        "export_id": str(event.id),
                        "prepared": event.created.isoformat(),
                        "rows": event.count,
                        "parts": parts,
                        "handoff": event.extra["digest"],
                    },
                    indent=2,
                )
                + "\n",
            )
        spool.seek(0)
        return FileResponse(
            spool, as_attachment=True, filename="sangam-actions.zip", content_type="application/zip"
        )
    except Exception:
        spool.close()
        raise


def sheet(actor, kind, header, rows, extra, *, count=None):
    count = len(rows) if count is None else count
    event = PreparedExport(actor, kind, count, actor.site, extra)
    if kind == "actions" and count > EXPORT_LIMIT:
        event.response = action_archive(event, header, rows)
    else:
        check_row_limit(count)
        content = list(csv_records(event, header, rows))
        if len(content) != count + 1:
            raise Invalid("The export changed. Reopen Reports and try again.")
        event.response = attachment(b"".join(content), "text/csv; charset=utf-8", kind + ".csv")
    return event


def close_pdf(actor, close, *, defer=False):
    snap = close.snapshot
    approval = close.approval
    event = PreparedExport(actor, "close", len(snap["lines"]), close, {"digest": close.digest})
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        title="Settlement close · " + snap["advice"],
        author="Sangam",
        topMargin=78,
        bottomMargin=65,
        leftMargin=36,
        rightMargin=36,
    )
    ink = "#142638"
    teal = "#007660"
    grey = "#52657a"

    def para(text, size=9, bold=False, color=ink, right=False, width=None):
        weight = "Bold" if bold else "Regular"
        markup, shaped = pdf_text(text, weight)
        if right and width and "₹" in str(text):
            measured = pdfmetrics.stringWidth(str(text).replace("−", "-"), weight, size)
            size = min(size, size * (width - 12.5) / measured)
        paragraph = ShapedParagraph if shaped else Paragraph
        return paragraph(
            markup,
            ParagraphStyle(
                "body",
                fontName=weight,
                shaping=shaped,
                fontSize=size,
                leading=size * 1.42,
                textColor=colors.HexColor(color),
                alignment=TA_RIGHT if right else 0,
            ),
        )

    def chrome(c, d):
        c.saveState()
        c.setFont("Bold", 17)
        c.setFillColor(colors.HexColor(teal))
        c.drawString(42, 799, "Sangam")
        c.setFont("Regular", 8.5)
        c.setFillColor(colors.HexColor(grey))
        c.drawRightString(
            553,
            799,
            "APPROVED CLOSE     /     " + ("FICTIONAL DATA" if settings.DEMO else "CONFIDENTIAL"),
        )
        c.setStrokeColor(colors.HexColor("#dfe7ea"))
        c.line(42, 784, 553, 784)
        c.line(42, 59, 553, 59)
        c.setFont("Regular", 7.3)
        c.drawString(42, 46, "Snapshot SHA-256   " + close.digest)
        recipient = para(
            f"Prepared for {actor.name} ({str(actor.pk)[:12]})   ·   "
            + timezone.localtime(event.created).strftime("%d %b %Y %H:%M IST"),
            7.5,
            color=grey,
        )
        _, height = recipient.wrap(390, 40)
        recipient.drawOn(c, 42, 40 - height)
        c.setFont("Regular", 7.5)
        c.drawRightString(553, 31, str(event.id)[:12] + "    /    " + str(d.page))
        c.restoreState()

    story = []

    def section(title):
        story.extend((CondPageBreak(102), Spacer(1, 14), para(title, 11, True, teal), Spacer(1, 6)))

    def table(header, rows, widths, numeric=()):
        data = [[para(c, 8, True, grey, i in numeric) for i, c in enumerate(header)]]
        for row in rows:
            data.append(
                [
                    para(c if c != "" else "—", 8, False, ink, i in numeric, widths[i])
                    for i, c in enumerate(row)
                ]
            )
        tab = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
        tab.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef5f4")),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#dce6ec")),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.append(tab)

    story.extend(
        [
            para(
                snap["site"]
                + "  /  "
                + snap["payer"]
                + (f" ({snap['payer_code']})" if snap.get("payer_code") else ""),
                10,
                True,
                grey,
            ),
            Spacer(1, 3),
            para(snap["advice"], 20, True),
            para(
                ("Closed with exceptions" if snap["exceptions"] else "Closed")
                + "    ·    "
                + snap["entered"]
                + "    ·    "
                + snap["account"]
                + "    ·    "
                + snap["evidence"],
                10,
                True,
                teal,
            ),
            Spacer(1, 8),
            para(
                "Prepared by "
                + approval.maker.name
                + f" ({str(approval.maker_id)[:12]})  /  Signed by "
                + approval.reviewer.name
                + f" ({str(approval.reviewer_id)[:12]})  /  "
                + timezone.localtime(close.created).strftime("%d %b %Y %H:%M IST")
            ),
        ]
    )
    if snap.get("site_id"):
        story.append(
            para(f"Site ID {snap['site_id']}    /    Close ID {close.pk}", 7.5, color=grey)
        )
    if not snap.get("schema"):
        story.append(
            para(
                "Legacy close. Reconcile missing line proof and bank references with the original sources.",
                9,
                True,
            )
        )
    section("Settlement bridge · INR")
    table(
        ["Allowed", "Withheld", "Adjustment", "Net advised", "Matched", "Open¹"],
        [[inr(snap[k]) for k in ("gross", "tax", "adjustment", "net", "cash", "outstanding")]],
        [86, 78, 86, 87, 88, 85],
        range(6),
    )
    story.extend(
        [
            Spacer(1, 5),
            para(
                "¹ Sum of absolute open amounts. Tax, offsets and allowance questions remain separate. No recovery is inferred.",
                8,
                False,
                grey,
            ),
        ]
    )
    if "allowance_gap" in snap:
        story.extend(
            (
                Spacer(1, 5),
                para(
                    f"Case shortfalls across linked allowances {inr(snap['allowance_gap'])}   ·   Unverified expectations {snap['unknown']}",
                    9,
                    True,
                ),
                para(
                    "A shortfall is a question about the payer share. Finance must verify its cause separately.",
                    8,
                    False,
                    grey,
                ),
            )
        )
    cov = snap["coverage"]
    section("Source controls")
    if cov.get("windows"):
        story.append(
            para("Only the listed intervals were verified. Totals count overlaps once.", 9, True)
        )
        table(
            ["Checked dates", "Verified by / Proof", "Lines / Advice", "Entries / Bank"],
            [
                [
                    f"{w['start']} to {w['end']}",
                    f"{w['verified_by']} / {w['proof']}",
                    f"{w['line_count']} / {inr(w['advice_total'])}",
                    f"{w['bank_count']} / {inr(w['bank_total'])}",
                ]
                for w in cov["windows"]
            ],
            [137, 139, 117, 117],
            (2, 3),
        )
    else:
        story.append(
            para(f"{cov['start']} to {cov['end']}  ·  {cov['verified_by']}  ·  {cov['proof']}")
        )
    scope = "for this advice" if snap.get("schema") == 2 else "in checked period"
    story.append(
        para(
            f"{cov['line_count']} advice lines / {inr(cov['advice_total'])}   ·   {cov['bank_count']} bank entries / {inr(cov['bank_total'])}   ·   Unallocated {scope} {inr(cov.get('unallocated'))}"
        )
    )
    section("Advice lines")
    metrics = ("expected", "gross", "tax", "adjustment", "net", "matched")
    headings = ("Expected", "Allowed", "Tax", "Adjustment", "Net", "Matched")
    widths = [108, 74, 66, 58, 71, 66, 67]
    wide = any(
        pdfmetrics.stringWidth(inr(r[key]).replace("−", "-"), "Regular", 7) > width - 12.5
        for r in snap["lines"]
        for key, width in zip(metrics, widths[1:], strict=True)
    )
    columns = 3 if wide else 6
    for start in range(0, len(metrics), columns):
        group = slice(start, start + columns)
        table(
            ["Case / Line", *headings[group]],
            [
                [r["case"] + " / " + r["token"], *[inr(r[k]) for k in metrics[group]]]
                for r in snap["lines"]
            ],
            [150, 120, 120, 120] if wide else widths,
            range(1, columns + 1),
        )
    section("Basis and adjustments")
    table(
        ["Line / Kind", "Basis / Claim proof", "Line proof", "Adjustment / Prior", "Amount open"],
        [
            [
                " / ".join(filter(None, (r["token"], r.get("kind")))),
                " / ".join(filter(None, (r["basis"], r["proof"]))),
                r.get("line_proof", "Legacy sheet"),
                " / ".join(filter(None, (r.get("adjustment_type"), r["prior"]))),
                inr(r["outstanding"]),
            ]
            for r in snap["lines"]
        ],
        [76, 93, 119, 128, 94],
        (4,),
    )
    links = [
        [r["token"], a["entry"], a["date"], inr(a["amount"]), a["evidence"], a.get("maker", "")]
        for r in snap["lines"]
        for a in r["links"]
    ]
    section("Bank evidence")
    if links:
        table(
            ["Line", "Entry", "Posted", "Amount", "Proof", "Matched by"],
            links,
            [64, 93, 74, 76, 92, 111],
            (3,),
        )
    else:
        story.append(para("No confirmed allocations."))
    if snap["exceptions"]:
        story.append(CondPageBreak(min(315, 91 + 39 * len(snap["exceptions"]))))
    section("Open questions at sign-off")
    if snap["exceptions"]:
        table(
            [
                "Reference",
                "Type / State",
                "Amount",
                "Owner / Cover",
                "Next action / Date",
                "Cutoff (IST)",
            ],
            [
                [
                    " / ".join(filter(None, (x["reference"], x.get("line"), x.get("posted")))),
                    x["kind"] + " · " + x["state"],
                    inr(x["amount"]),
                    x["owner"] + " / " + x["deputy"],
                    x["action"] + " · " + x["next"],
                    x["due"][:16].replace("T", " ")
                    if x["due"]
                    else ("Verify today" if x["verification_required"] else "—"),
                ]
                for x in snap["exceptions"]
            ],
            [83, 99, 65, 90, 100, 73],
            (2,),
        )
    else:
        story.append(para("No open questions at sign-off."))
    if snap["exceptions"]:
        section("Evidence and filing instructions")
        rows = []
        for x in snap["exceptions"]:
            terms = x.get("terms")
            basis = event_info = submission = ""
            if terms:
                basis = (
                    f"{terms['alias']} v{terms['version']} / {terms['clause']} / {terms['source']}"
                )
                event_info = f"{terms['trigger']} · {terms['event']} / {terms['proof']} / {terms['confirmed']}"
                submission = terms["channel"].title() + (
                    " · retain receipt" if terms["receipt"] else ""
                )
            elif x["verification_required"]:
                basis = "Verify today"
            elif x["due"]:
                basis = "See original rule"
            rows.append(
                [
                    " / ".join(
                        filter(None, (x["reference"], x["kind"], x.get("advice"), x.get("line")))
                    ),
                    (f"Opened {x['opening_reference']} / " if x.get("opening_reference") else "")
                    + (x["evidence"] or "Pending"),
                    basis,
                    event_info,
                    submission,
                ]
            )
        table(
            ["Question", "Evidence", "Agreement", "Event / Proof / Verifier", "Channel"],
            rows,
            [122, 74, 104, 134, 76],
        )
        story.extend(
            [
                Spacer(1, 7),
                para(
                    "The hospital sends any response. Check the current worklist before acting on an earlier close.",
                    8,
                    False,
                    grey,
                ),
            ]
        )
    # The footer identifies the immutable decision on every page.
    doc.build(story, onFirstPage=chrome, onLaterPages=chrome)
    event.response = attachment(
        buffer.getvalue(), "application/pdf", "close-" + snap["advice"] + ".pdf"
    )
    return event if defer else event.release()
