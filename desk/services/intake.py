"""Strict, bounded input and signed short-lived previews. Only validated fields ever round-trip."""

import csv
import io
import re
from datetime import date
from decimal import Decimal
from uuid import UUID

from django.core import signing
from django.utils import timezone

from desk.intake import MAX_BYTES
from desk.models import Claim, Credit, Line, Payer, Run
from desk.services.base import ACCOUNTS, BILLING, Conflict, Invalid, digest, require

TOKEN = r"[A-Z]{1,6}-[A-Z0-9]{1,8}(?:-[A-Z0-9]{1,8}){0,2}"
MONEY = re.compile(r"-?(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,2})?")
ADVICE_HEADER = (
    "line",
    "claim",
    "kind",
    "expected",
    "basis",
    "evidence",
    "gross",
    "tax",
    "adjustment",
    "adjustment_type",
    "prior_run",
    "prior_line",
    "net",
    "reason",
)
BANK_HEADER = ("transaction", "posted", "value_date", "amount", "reference")
HEADERS = {"advice": ADVICE_HEADER, "bank": BANK_HEADER}


def token(value, field="evidence", *, optional=False):
    if optional and not value:
        return ""
    if (
        not isinstance(value, str)
        or not re.fullmatch(TOKEN, value)
        or len(value) > 32
        or not any(d.isdigit() for d in value)
    ):
        raise Invalid(
            f"{field.capitalize()} must be an opaque token such as REF-1042, with at least one digit."
        )
    if len(re.sub(r"\D", "", value)) >= 10:
        raise Invalid(f"Use a short non-identifying {field} token.")
    return value


def money(value, field="amount", *, signed=False, optional=False):
    if optional and value == "":
        return None
    if not isinstance(value, str) or not MONEY.fullmatch(value):
        raise Invalid(f"{field.capitalize()} must use plain rupees and at most two decimal places.")
    result = int(Decimal(value) * 100)
    if result < 0 and not signed:
        raise Invalid(f"{field.capitalize()} cannot be negative.")
    return result


def day(value, field="date", *, future=False, optional=False):
    if not value and optional:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise Invalid(f"{field.capitalize()} must use YYYY-MM-DD.")
    try:
        result = date.fromisoformat(value)
    except ValueError as exc:
        raise Invalid(f"{field.capitalize()} must be a valid date.") from exc
    if result.year < 2000 or result.year > 2100:
        raise Invalid(f"{field.capitalize()} must be from 2000 to 2100.")
    if not future and result > timezone.localdate():
        raise Invalid(f"{field.capitalize()} cannot be in the future.")
    return result


def count(value, field="count", *, zero=False, limit=100):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9]{1,6}", value)
        or not (int(not zero) <= int(value) <= limit)
    ):
        raise Invalid(f"Check {field}. Enter a whole number from {int(not zero)} to {limit}.")
    return int(value)


def choice(value, choices, field):
    if value not in choices:
        raise Invalid(f"Choose an allowed {field}.")
    return value


def as_uuid(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise Invalid("Choose a valid record from this hospital.") from exc


def oversized(kind):
    if kind == "advice":
        return Invalid(
            "One advice must fit in 100 rows and 256 KiB. Do not split an advice or change its ID. "
            "Keep the original intact and escalate it to finance for manual review."
        )
    return Invalid(
        "Bank imports accept up to 100 rows and 256 KiB. Use separate bank extracts "
        "with independently checked counts and totals for each batch."
    )


def read_csv(file, kind):
    if not file or not file.name.lower().endswith(".csv"):
        raise Invalid("Choose a UTF-8 CSV file up to 256 KiB.")
    if file.size > MAX_BYTES:
        raise oversized(kind)
    try:
        raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise oversized(kind)
        text = raw.decode("utf-8-sig")
        if "\x00" in text:
            raise Invalid("Remove binary characters and use the approved template.")
        parser = csv.reader(io.StringIO(text, newline=""), strict=True)
        header = next(parser, None)
        if header != list(HEADERS[kind]):
            raise Invalid(
                "Columns must match the approved template exactly. Remove all extra information."
            )
        rows = []
        for i, row in enumerate(parser, start=2):
            if i > 101:
                raise oversized(kind)
            if len(row) != len(header) or any(len(v) > 32 or v.strip() != v for v in row):
                raise Invalid(f"Row {i}. Check column count, length and whitespace.")
            rows.append(dict(zip(header, row, strict=True)))
    except (UnicodeError, csv.Error) as exc:
        raise Invalid("The file must contain valid comma-separated UTF-8 text.") from exc
    if not rows:
        raise Invalid("The file contains no entries.")
    return rows


def validate_line(row):
    expected = money(row["expected"], "expected", optional=True)
    kind = choice(row["kind"], Line.Kind.values, "line kind")
    basis = choice(row["basis"], set(Claim.Basis.values) - {"adjusted"}, "basis")
    evidence = token(row["evidence"], optional=True)
    if (
        expected is None
        and basis != Claim.Basis.UNKNOWN
        or expected is not None
        and (basis == Claim.Basis.UNKNOWN or not evidence)
    ):
        raise Invalid(
            "Enter a basis and evidence for a known expectation. Otherwise leave expected blank and use unknown."
        )
    if kind == Line.Kind.SUPPLEMENT and expected is not None:
        raise Invalid(
            "A supplement uses the original expectation. Leave expected blank and use unknown."
        )
    gross = money(row["gross"], "gross allowed")
    tax = money(row["tax"], "withholding")
    adjustment = money(row["adjustment"], "adjustment", signed=True)
    at = choice(row["adjustment_type"], Line.Adjust.values, "adjustment type")
    net = money(row["net"], "net", signed=True)
    if tax > gross or gross - tax + adjustment != net:
        raise Invalid(
            "Net must equal gross minus tax plus the signed adjustment. Tax must not exceed gross."
        )
    prior_run = token(row["prior_run"], "prior advice", optional=True)
    prior_line = token(row["prior_line"], "prior line", optional=True)
    if adjustment:
        if not (prior_run and prior_line and evidence):
            raise Invalid("An adjustment requires a prior advice, line and supporting evidence.")
        if (
            adjustment > 0
            and at != "addition"
            or adjustment < 0
            and at not in ("offset", "clawback")
        ):
            raise Invalid("Make the adjustment type agree with its sign.")
    elif at != "none" or prior_run or prior_line:
        raise Invalid("Only use prior references for a signed adjustment.")
    return {
        "token": token(row["line"], "line"),
        "claim": token(row["claim"], "case"),
        "kind": kind,
        "expected": expected,
        "basis": basis,
        "evidence": evidence,
        "gross": gross,
        "tax": tax,
        "adjustment": adjustment,
        "adjustment_type": at,
        "prior_run": prior_run,
        "prior_line": prior_line,
        "net": net,
        "reason": choice(row["reason"], Line.Reason.values, "reason"),
    }


def validate_credit(row):
    amount = money(row["amount"], signed=True)
    if not amount:
        raise Invalid("Use a non-zero amount for each bank entry.")
    return {
        "token": token(row["transaction"], "transaction"),
        "amount": amount,
        "posted": day(row["posted"], "posting date").isoformat(),
        "value_date": day(row["value_date"], "value date").isoformat(),
        "reference": token(row["reference"], "transfer reference", optional=True),
    }


def make_preview(actor, kind, fields, rows):
    """Input is strings. Output is only opaque tokens, enumerations, dates and integer paise."""
    choice(kind, HEADERS, "source type")
    require(actor, BILLING if kind == "advice" else ACCOUNTS)
    payer = Payer.objects.filter(
        site_id=actor.site_id, id=as_uuid(fields.get("payer")), enabled=True
    ).first()
    if not payer:
        raise Invalid("Choose an active payer.")
    declared = fields.get("count", "")
    if len(rows) > 100 or (
        isinstance(declared, str)
        and declared.isascii()
        and declared.isdigit()
        and (len(declared) > 3 or int(declared) > 100)
    ):
        raise oversized(kind)
    size = count(declared, "row count")
    if len(rows) != size:
        raise Invalid("Row count differs from the independent control.")
    cleared = []
    seen = set()
    claims = set()
    for n, row in enumerate(rows, 2):
        try:
            if set(row) != set(HEADERS[kind]):
                raise Invalid("Use the exact template fields.")
            item = (validate_line if kind == "advice" else validate_credit)(row)
            if item["token"] in seen:
                raise Invalid("A source key is repeated in this file.")
            seen.add(item["token"])
            if kind == "advice":
                if item["claim"] in claims:
                    raise Invalid("Combine rows per case within the same advice.")
                claims.add(item["claim"])
            cleared.append(item)
        except Invalid as exc:
            raise Invalid(f"Row {n}. {exc}") from exc
    proof = token(fields.get("source"), "source")
    net = money(fields.get("net"), "net control", signed=True)
    if net != sum(row["net" if kind == "advice" else "amount"] for row in cleared):
        raise Invalid("The net control differs from the sum of the rows. No entries were posted.")
    data = {
        "kind": kind,
        "payer": str(payer.id),
        "source": proof,
        "net": net,
        "count": size,
        "rows": cleared,
    }
    if kind == "advice":
        ref = token(fields.get("ref"), "advice")
        decision = day(fields.get("decision"), "decision")
        received = day(fields.get("received"), "advice receipt")
        if decision > received:
            raise Invalid("Advice cannot arrive before the payer decision.")
        gross = money(fields.get("gross"), "gross control")
        if gross != sum(row["gross"] for row in cleared):
            raise Invalid("The gross control differs from the sum of the rows.")
        data.update(
            ref=ref,
            decision=decision.isoformat(),
            received=received.isoformat(),
            gross=gross,
            replaces=token(fields.get("replaces"), "superseded run", optional=True),
        )
    return data


def verify_sources(site, data):
    """Repeat inside the write transaction. Resolve source keys using the site's payer."""
    payer = Payer.objects.filter(site=site, id=data["payer"], enabled=True).first()
    if not payer:
        raise Conflict("The payer is no longer active.")
    if data["kind"] == "bank":
        if Credit.objects.filter(site=site, token__in=[c["token"] for c in data["rows"]]).exists():
            raise Conflict(
                "A bank token is already on file. Review existing entries before continuing."
            )
        return payer
    if Run.objects.filter(site=site, payer=payer, ref=data["ref"]).exists():
        raise Conflict(
            "This advice is already on file. Use the original run or request a correction."
        )
    if (
        data["replaces"]
        and not Run.objects.filter(
            site=site, payer=payer, ref=data["replaces"], status="void", replacement__isnull=True
        ).exists()
    ):
        raise Conflict("The original must be voided, with no existing replacement.")
    keys = [r["claim"] for r in data["rows"]]
    active_claims = set(
        Line.objects.filter(site=site, claim__payer=payer, claim__token__in=keys, kind="initial")
        .exclude(run__status="void")
        .values_list("claim__token", flat=True)
    )
    for i, row in enumerate(data["rows"], 2):
        if (row["claim"] in active_claims) != (row["kind"] == "supplement"):
            raise Conflict(
                f"Row {i}. Use initial for a new case and supplement for an existing one."
            )
        if (
            row["adjustment"]
            and not Line.objects.filter(
                site=site, run__payer=payer, run__ref=row["prior_run"], token=row["prior_line"]
            )
            .exclude(run__status="void")
            .exists()
        ):
            raise Conflict(f"Row {i}. The prior line must be active under this payer.")
    return payer


def sign_preview(actor, data):
    return signing.dumps(
        {
            "actor": str(actor.pk),
            "site": str(actor.site_id),
            "version": actor.version,
            "data": data,
        },
        salt="sangam.cleaned-import.v1",
        compress=True,
    )


def open_preview(actor, signed):
    try:
        item = signing.loads(signed, salt="sangam.cleaned-import.v1", max_age=600)
    except signing.BadSignature as exc:
        raise Conflict("This preview expired or changed. Review a fresh copy.") from exc
    if (str(actor.pk), str(actor.site_id), actor.version) != (
        item["actor"],
        item["site"],
        item["version"],
    ):
        raise Conflict("This preview belongs to another user, site or session role.")
    return item["data"]


def fingerprint(data):
    return digest({**data, "rows": sorted(data["rows"], key=lambda row: row["token"])})
