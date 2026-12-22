"""Turn a signed snapshot into text and tables for the local typesetter."""

import json
import logging
import unicodedata
from functools import cache
from pathlib import Path

import typst
import uharfbuzz
from django.conf import settings
from django.utils import timezone

from desk.services.base import Invalid
from desk.templatetags.presentation import inr

FONTS = Path(__file__).with_name("fonts")
TEMPLATE = Path(__file__).with_name("close.typ")


@cache
def supported_characters():
    # Only the bundled regular and bold faces can be used, even on a host
    # with additional fonts. Refuse a missing glyph before issuing a copy.
    def repertoire(weight):
        codes = set()
        for family in ("NotoSans", "NotoSansDevanagari"):
            face = uharfbuzz.Face((FONTS / f"{family}-{weight}.ttf").read_bytes())
            codes.update(face.unicodes)
        return codes

    return frozenset(repertoire("Regular") & repertoire("Bold"))


def printable(value):
    value = unicodedata.normalize("NFC", str(value)).replace("−", "-")
    if value.isascii() and value.isprintable():
        return value
    codes = supported_characters()
    if any(
        ord(c) not in codes
        or (unicodedata.category(c).startswith("C") and c not in ("\u200c", "\u200d"))
        for c in value
    ):
        raise Invalid(
            "The signed sheet contains a character outside the embedded Latin and "
            "Devanagari fonts. Read the complete approved sheet in the browser. No PDF was issued."
        )
    return value


def sheet_data(close, actor, export_id, created):
    snap = close.snapshot
    approval = close.approval
    sections = []

    def section(title):
        sections.append({"title": title, "items": []})

    def note(text, *, emphasis=False):
        sections[-1]["items"].append({"text": printable(text), "emphasis": emphasis})

    def table(header, rows, widths, numeric=()):
        sections[-1]["items"].append(
            {
                "header": header,
                "rows": [[printable(c) if c != "" else "—" for c in row] for row in rows],
                "widths": widths,
                "numeric": list(numeric),
            }
        )

    section("Settlement bridge · INR")
    totals = [inr(snap[k]) for k in ("gross", "tax", "adjustment", "net", "cash", "outstanding")]
    labels = ["Allowed", "Withheld", "Adjustment", "Net advised", "Matched", "Open¹"]
    # Print large amounts at full size in two rows, never breaking a number
    # at a comma, minus sign or decimal point.
    stride = 3 if any(len(v) > 14 for v in totals) else 6
    for start in range(0, 6, stride):
        group = slice(start, start + stride)
        table(labels[group], [totals[group]], [510 // stride] * stride, range(stride))
    note(
        "¹ Sum of absolute open amounts. Tax, offsets and allowance questions remain separate. "
        "No recovery is inferred."
    )
    if "allowance_gap" in snap:
        note(
            f"Case shortfalls across linked allowances {inr(snap['allowance_gap'])}   ·   "
            f"Unverified expectations {snap['unknown']}",
            emphasis=True,
        )
        note(
            "A shortfall is a question about the payer share. Finance must verify its cause separately."
        )

    cov = snap["coverage"]
    section("Source controls")
    if cov.get("windows"):
        note("Only the listed intervals were verified. Totals count overlaps once.", emphasis=True)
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
        note(f"{cov['start']} to {cov['end']}  ·  {cov['verified_by']}  ·  {cov['proof']}")
    scope = "for this advice" if snap.get("schema") == 2 else "in checked period"
    note(
        f"{cov['line_count']} advice lines / {inr(cov['advice_total'])}   ·   "
        f"{cov['bank_count']} bank entries / {inr(cov['bank_total'])}   ·   "
        f"Unallocated {scope} {inr(cov.get('unallocated'))}"
    )

    section("Advice lines")
    metrics = ("expected", "gross", "tax", "adjustment", "net", "matched")
    headings = ("Expected", "Allowed", "Tax", "Adjustment", "Net", "Matched")
    stride = 3 if any(len(inr(r[k])) > 10 for r in snap["lines"] for k in metrics) else 6
    widths = [150, 120, 120, 120] if stride == 3 else [108, 74, 66, 58, 71, 66, 67]
    for start in range(0, len(metrics), stride):
        group = slice(start, start + stride)
        table(
            ["Case / Line", *headings[group]],
            [
                [r["case"] + " / " + r["token"], *[inr(r[k]) for k in metrics[group]]]
                for r in snap["lines"]
            ],
            widths,
            range(1, stride + 1),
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
            [64, 90, 69, 86, 90, 111],
            (3,),
        )
    else:
        note("No confirmed allocations.")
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
            [76, 98, 81, 98, 92, 65],
            (2,),
        )
    else:
        note("No open questions at sign-off.")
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
        note(
            "The hospital sends any response. Check the current worklist before acting on an earlier close."
        )

    def person(member):
        return f"{member.name} ({str(member.pk)[:12]})"

    def time(value):
        return timezone.localtime(value).strftime("%d %b %Y %H:%M IST")

    return {
        "classification": "FICTIONAL DATA" if settings.DEMO else "CONFIDENTIAL",
        "site": printable(
            snap["site"]
            + "  /  "
            + snap["payer"]
            + (f" ({snap['payer_code']})" if snap.get("payer_code") else "")
        ),
        "title": printable(snap["advice"]),
        "status": printable(
            "    ·    ".join(
                [
                    "Closed with exceptions" if snap["exceptions"] else "Closed",
                    snap["entered"],
                    snap["account"],
                    snap["evidence"],
                ]
            )
        ),
        "signed": printable(
            f"Prepared by {person(approval.maker)}  /  "
            f"Signed by {person(approval.reviewer)}  /  {time(close.created)}"
        ),
        "identity": f"Site ID {snap['site_id']}    /    Close ID {close.pk}"
        if snap.get("site_id")
        else "",
        "legacy": not snap.get("schema"),
        "sections": sections,
        "digest": close.digest,
        "recipient": printable(f"Prepared for {person(actor)}   ·   {time(created)}"),
        "export": str(export_id),
    }


def render_close(close, actor, export_id, created):
    # Compile only reviewed source. Every variable string is inert JSON, never
    # markup, a path, a template substitution or an executable expression.
    try:
        sheet = sheet_data(close, actor, export_id, created)
        document, warnings = typst.compile_with_warnings(
            TEMPLATE.read_bytes(),
            root=FONTS,
            font_paths=[FONTS],
            ignore_system_fonts=True,
            sys_inputs={"sheet": json.dumps(sheet, ensure_ascii=False)},
        )
        if not warnings:
            return document
    except typst.TypstError, OSError:
        pass
    # Diagnostics can contain rendered values or local paths.
    logging.getLogger("sangam").error('{"event":"close_pdf_render_failed"}')
    raise Invalid(
        "The signed sheet could not be rendered reliably. Read the complete approved "
        "sheet in the browser and notify your finance lead. No PDF was issued."
    )
