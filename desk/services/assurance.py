"""Independent recomputation from committed facts. No screen totals or ledger write helpers."""

import hashlib
import json
from collections import Counter, defaultdict
from uuid import UUID

from django.utils import timezone

from desk.models import (
    Allocation,
    Approval,
    Audit,
    Claim,
    Close,
    Coverage,
    Credit,
    Issue,
    Line,
    Membership,
    Payer,
    Receipt,
    Rule,
    Run,
)
from desk.services.base import audit_hash, digest, eligible_owners

FACT_SCHEMA = 1


def financial_fingerprint(site):
    """A deterministic, streaming commitment for an exact-point restore.

    Store only the result outside the site. Exclude volatile verification
    timestamps. Bump FACT_SCHEMA when changing this projection or its encoding.
    """
    result = hashlib.sha256()

    def feed(value):
        result.update(
            json.dumps(value, default=str, sort_keys=True, separators=(",", ":")).encode("ascii")
        )
        result.update(b"\n")

    feed([FACT_SCHEMA, site.pk, site.organisation_id, site.name, site.account, site.city])
    for model in (
        Membership,
        Payer,
        Claim,
        Run,
        Line,
        Credit,
        Allocation,
        Coverage,
        Rule,
        Issue,
        Approval,
        Close,
        Receipt,
    ):
        fields = sorted(f.attname for f in model._meta.concrete_fields)
        feed([model._meta.label_lower, fields])
        rows = model.objects.filter(site=site).order_by("pk").values_list(*fields)
        for row in rows.iterator(chunk_size=300):
            feed(row)
    return result.hexdigest()


def verify(site):
    """Return only non-sensitive categories and counts. Never mutate financial facts."""
    errors = Counter()

    def check(condition, reason):
        if not condition:
            errors[reason] += 1

    prior = "0" * 64
    sequence = 0
    signed = {}
    opened = {}
    for item in Audit.objects.filter(site=site).order_by("order").iterator(chunk_size=500):
        sequence += 1
        actual = audit_hash(
            site.pk,
            item.order,
            item.actor_id,
            item.kind,
            item.subject,
            item.summary,
            item.data,
            item.previous,
        )
        check(
            item.order == sequence and item.previous == prior and item.digest == actual,
            "audit_chain",
        )
        if item.kind == "approval.approved":
            signed[item.data.get("request")] = item.data.get("digest")
        if item.data.get("opening_reference") and item.kind in (
            "exception.opened",
            "query.identified",
        ):
            opened[item.subject] = item.data["opening_reference"]
        prior = item.digest
    actors = set(eligible_owners(site.pk).values_list("pk", flat=True))
    runs = Run.objects.filter(site=site).in_bulk()
    lines = Line.objects.filter(site=site).select_related("claim").in_bulk()
    entries = Credit.objects.filter(site=site).in_bulk()
    postings = Allocation.objects.filter(site=site).in_bulk()
    issues = Issue.objects.filter(site=site).select_related("rule")
    net, allowed, counted, paid, used, allowed_claims = map(lambda _: Counter(), range(6))
    originals = Counter()
    supplements = defaultdict(list)
    offset_claims = set()
    source_lines = {}
    for line in lines.values():
        run = runs[line.run_id]
        source_lines[run.pk, line.token] = line
        check(line.claim.payer_id == run.payer_id, "claim_scope")
        check(
            line.net == line.gross - line.tax + line.adjustment and 0 <= line.tax <= line.gross,
            "line_bridge",
        )
        check(bool(line.prior_id) == bool(line.adjustment), "adjustment_link")
        if line.prior_id:
            parent = runs[lines[line.prior_id].run_id]
            check(
                parent.payer_id == run.payer_id
                and (parent.status != "void" or run.status == "void"),
                "adjustment_scope",
            )
        net[line.run_id] += line.net
        allowed[line.run_id] += line.gross
        counted[line.run_id] += 1
        if run.status != "void":
            allowed_claims[line.claim_id] += line.gross
            originals[line.claim_id] += int(line.kind == "initial")
            if line.kind == "supplement" and line.net > 0:
                supplements[line.claim_id].append(line)
            if line.adjustment_type in ("clawback", "offset") and line.prior_id:
                offset_claims.add(lines[line.prior_id].claim_id)
    for total in originals.values():
        check(total == 1, "claim_origin")
    for run in runs.values():
        check(
            (counted[run.id], net[run.id], allowed[run.id])
            == (run.line_count, run.net_control, run.gross_control),
            "source_control",
        )
    for a in postings.values():
        c = entries[a.credit_id]
        line = lines[a.line_id]
        check(runs[line.run_id].payer_id == c.payer_id, "posting_scope")
        if a.reverses_id:
            original = postings[a.reverses_id]
            check(
                original.line_id == line.id
                and original.credit_id == c.id
                and original.amount == -a.amount
                and not original.reverses_id,
                "reversal",
            )
        else:
            check(a.amount * c.amount > 0 and a.amount * line.net > 0, "direction")
        used[c.id] += a.amount
        paid[line.id] += a.amount
    check(sum(used.values()) == sum(paid.values()), "bank_bridge")
    by_source = {}
    pending = 0
    for issue in issues.iterator(chunk_size=500):
        by_source[(issue.kind, issue.line_id or issue.credit_id)] = issue
        if issue.pk in opened:
            check(issue.opening_reference == opened[issue.pk], "query_reference")
        if issue.state != "resolved":
            pending += 1
            check(
                issue.owner_id in actors
                and issue.deputy_id in actors
                and issue.owner_id != issue.deputy_id,
                "assignment",
            )
            if issue.due:
                rule = issue.rule
                check(
                    bool(
                        rule
                        and rule.approved_at
                        and not rule.superseded_at
                        and issue.trigger_date
                        and issue.trigger_proof
                        and issue.confirmed_by_id
                    ),
                    "deadline_source",
                )
                if rule and issue.trigger_date:
                    from desk.services.reviews import due_at

                    check(issue.due == due_at(rule, issue.trigger_date), "deadline_value")
                    run = runs[lines[issue.line_id].run_id] if issue.line_id else None
                    check(
                        run
                        and rule.payer_id == run.payer_id
                        and rule.scope == issue.kind
                        and rule.valid_from <= run.decision
                        and (rule.valid_to is None or run.decision <= rule.valid_to),
                        "deadline_scope",
                    )

    def balance(value, applied, record, kind, is_void):
        check(min(0, value) <= applied <= max(0, value), "balance_limit")
        if is_void:
            check(applied == 0, "void_allocated")
            return
        expected = value - applied
        ticket = by_source.get((kind, record.pk))
        if expected:
            check(
                ticket and ticket.state != "resolved" and ticket.amount == expected, "open_balance"
            )
        elif ticket:
            check(ticket.state == "resolved" and ticket.amount == 0, "closed_balance")

    for obj in entries.values():
        balance(obj.amount, used[obj.pk], obj, "unapplied", obj.voided)
    for line in lines.values():
        run = runs[line.run_id]
        balance(line.net, paid[line.id], line, "cash", run.status == "void")
        if run.status == "void":
            continue
        if line.kind == "initial":
            gap = line.claim.expected
            gap = gap - allowed_claims[line.claim_id] if gap is not None else None
            item = by_source.get(("allowance", line.pk))
            if item and item.state == "resolved" and item.outcome == "paid":
                supporting = supplements[line.claim_id]
                check(
                    gap == 0
                    and supporting
                    and line.claim_id not in offset_claims
                    and all(s.gross > s.tax and s.net == paid[s.pk] for s in supporting),
                    "payment_evidence",
                )
            if gap is None or gap or item:
                check(
                    item and item.amount == gap and (gap is not None or item.state != "resolved"),
                    "allowance_gap",
                )
        for key, n in (("tax", line.tax), ("adjustment", line.adjustment)):
            if n:
                item = by_source.get((key, line.id))
                check(item and item.amount == n, key + "_amount")
    approved = Approval.objects.filter(site=site, state="approved").select_related(
        "reviewer", "maker"
    )
    for decision in approved.iterator(chunk_size=200):
        check(
            decision.reviewer_id
            and decision.maker.user_id != decision.reviewer.user_id
            and decision.digest == signed.get(str(decision.id)),
            "approval_trace",
        )
    close_ids = set()
    for close in (
        Close.objects.filter(site=site)
        .select_related("approval__reviewer", "run__payer")
        .iterator(chunk_size=200)
    ):
        close_ids.add(close.run_id)
        report = close.snapshot
        a = close.approval
        check(
            close.digest == digest(report) == a.digest
            and a.state == "approved"
            and a.payload == report
            and a.target == close.run_id
            and a.kind == "close",
            "snapshot_digest",
        )
        check(
            report.get("gross") == close.run.gross_control
            and report.get("net") == close.run.net_control
            and report.get("entered") == close.run.received.isoformat()
            and report.get("decision", close.run.decision.isoformat())
            == close.run.decision.isoformat()
            and report.get("evidence") == close.run.source
            and report.get("advice") == close.run.ref,
            "snapshot_control",
        )
        rows = report.get("lines", [])
        check(
            len(rows) == close.run.line_count
            and sum(x["net"] for x in rows) == report["net"]
            and sum(x["matched"] for x in rows) == report["cash"]
            and sum(abs(x["net"] - x["matched"]) for x in rows) == report["outstanding"],
            "snapshot_totals",
        )
        current_schema = report.get("schema") == 2
        if current_schema:
            check(
                report.get("site_id") == str(site.pk)
                and report.get("payer_code") == close.run.payer.code,
                "snapshot_scope",
            )
            check(
                a.reviewer and str(a.reviewer.user_id) not in report["preparers"],
                "snapshot_independence",
            )
        for record in rows:
            source = source_lines.get((close.run_id, record["token"]))
            check(
                source
                and source.claim.token == record["case"]
                and all(
                    record[key] == getattr(source, key)
                    for key in ("net", "gross", "tax", "adjustment")
                )
                and (
                    not current_schema
                    or (
                        record.get("line_proof") == source.evidence
                        and record.get("kind") == source.kind
                        and record.get("adjustment_type") == source.adjustment_type
                    )
                ),
                "snapshot_line",
            )
            check(
                sum(link["amount"] for link in record["links"]) == record["matched"],
                "snapshot_allocation",
            )
            for link in record["links"]:
                a = postings.get(UUID(link["id"]))
                check(
                    a
                    and a.amount == link["amount"]
                    and a.evidence == link["evidence"]
                    and lines[a.line_id].run_id == close.run_id
                    and lines[a.line_id].token == record["token"]
                    and entries[a.credit_id].token == link["entry"]
                    and entries[a.credit_id].posted.isoformat() == link["date"],
                    "snapshot_evidence",
                )
    for run in runs.values():
        if run.status in ("closed", "exceptions"):
            check(run.id in close_ids, "unsigned_close")
    return {
        "site": str(site.pk),
        "sequence": sequence,
        "digest": prior,
        "fact_schema": FACT_SCHEMA,
        "financial_digest": financial_fingerprint(site),
        "checked": timezone.now().isoformat(),
        "counts": {
            "runs": len(runs),
            "lines": len(lines),
            "entries": len(entries),
            "movements": len(postings),
            "unfinished": pending,
            "signed_runs": len(close_ids),
        },
        "errors": dict(errors),
    }
