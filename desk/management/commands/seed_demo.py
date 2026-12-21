"""Build a reproducible, entirely fictional desk through the normal financial services."""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from desk.models import Approval, Issue, Membership, Organisation, Payer, Site
from desk.services import approval, ledger, reviews
from desk.services.base import audit, workspace
from desk.services.intake import make_preview

PEOPLE = (
    ("meera", "Meera", "Shah", "finance"),
    ("aditya", "Aditya", "Rao", "finance"),
    ("riya", "Riya", "Patil", "billing"),
    ("kabir", "Kabir", "Joshi", "accounts"),
    ("tara", "Tara", "Desai", "auditor"),
)
PAYERS = (
    ("PRM", "Prism Health", "violet"),
    ("ARO", "Aroha General", "blue"),
    ("NIL", "Nila Assurance", "emerald"),
    ("CED", "Cedar Insurance", "amber"),
    ("ORB", "Orbis Health", "rose"),
)
HISTORY = [
    58,
    49,
    42,
    56,
    69,
    81,
    73,
    61,
    75,
    82,
    97,
    86,
    76,
    81,
    69,
    57,
    49,
    54,
    61,
    71,
    85,
    89,
    73,
    65,
    68,
    73,
    79,
    71,
    82,
    94,
]
LATEST = [
    69,
    76,
    74,
    83,
    95,
    88,
    71,
    61,
    74,
    83,
    111,
    103,
    86,
    94,
    89,
    74,
    67,
    80,
    107,
    122,
    112,
    93,
    102,
    119,
    138,
    121,
    98,
    109,
    82,
    74,
]


def people(site):
    result = {}
    for username, first, last, role in PEOPLE:
        name = "demo." + username
        person, created = get_user_model().objects.get_or_create(
            username=name, defaults={"first_name": first, "last_name": last}
        )
        if created:
            person.set_unusable_password()
            person.save()
        if (
            person.has_usable_password()
            or person.memberships.filter(site__organisation__synthetic=False).exists()
        ):
            raise CommandError("Demo users must be isolated.")
        result[username] = Membership.objects.create(site=site, user=person, role=role)
    return result


@transaction.atomic
def newsite(name, city, days=60):
    if Site.objects.filter(name=name, organisation__synthetic=True).exists():
        return
    org = Organisation.objects.create(name=name + " Group", synthetic=True)
    site = Site.objects.create(name=name, city=city, organisation=org, account="INR-01")
    users = people(site)
    billing, bank, lead, checker = (users[x] for x in ("riya", "kabir", "meera", "aditya"))
    today = timezone.localdate()

    def ago(n):
        return (today - timedelta(days=n)).isoformat()

    with workspace(site, write=True):
        audit(lead, "workspace.opened", site, "Opened a fictional settlement workspace.")
        payers = []
        for ix, (code, label, color) in enumerate(PAYERS):
            payer = Payer.objects.create(site=site, code=code, name=label, color=color)
            payers.append(payer)
            params = {
                "payer": payer.id,
                "valid_from": ago(400),
                "cutoff": "17:30",
                "scope": "allowance",
                "trigger": "advice",
                "checked": "yes",
                "alias": f"AGR-{100 + ix}",
                "clause": "SEC-14B",
                "evidence": f"DOC-{801 + ix}",
                "days": "15",
                "inclusive": "no",
                "calendar": "all",
                "channel": "portal",
                "receipt_required": "yes",
            }
            item = approval.new_rule(billing, params)
            approval.decide(checker, item, "approve")
            if ix == 0:
                item = approval.new_rule(
                    billing,
                    dict(
                        params,
                        scope="query",
                        trigger="query",
                        days="7",
                        clause="SEC-17",
                        calendar="work",
                    ),
                )
                approval.decide(checker, item, "approve")

        def credit(token, ref, value, date, payer):
            fields = {
                "count": "1",
                "source": "SRC-" + token.split("-")[1],
                "net": str(value),
                "payer": payer.id,
            }
            row = {
                "transaction": token,
                "amount": str(value),
                "posted": date,
                "value_date": date,
                "reference": ref,
            }
            return ledger.post(bank, make_preview(bank, "bank", fields, [row]))

        def match(run, entry, line, rupees):
            ledger.allocate(
                bank,
                entry.pk,
                line.pk,
                rupees * 100,
                "MAP-" + entry.token.split("-")[1],
                entry.version,
                run.version,
            )
            run.refresh_from_db()
            entry.refresh_from_db()

        def advice(ref, index, payer, age, rows):
            fields = {
                "payer": payer.id,
                "ref": ref,
                "decision": ago(age + 1),
                "received": ago(age),
                "count": str(len(rows)),
                "source": f"DOC-{index}",
                "net": str(sum(r[4] for r in rows)),
                "gross": str(sum(r[1] for r in rows)),
            }
            cleaned = []
            for ix, (expected, gross, tax, adjust, net) in enumerate(rows):
                cleaned.append(
                    {
                        "line": f"L-{ix + 1:02}",
                        "claim": f"CLM-{index}{ix + 1}",
                        "kind": "initial",
                        "expected": str(expected),
                        "basis": "contract",
                        "evidence": f"CON-{index}{ix + 1}",
                        "gross": str(gross),
                        "tax": str(tax),
                        "adjustment": str(adjust),
                        "net": str(net),
                        "adjustment_type": "offset" if adjust else "none",
                        "prior_run": "ADV-2043" if adjust else "",
                        "prior_line": "L-01" if adjust else "",
                        "reason": "short" if expected != gross else "none",
                    }
                )
            return ledger.post(billing, make_preview(billing, "advice", fields, cleaned))

        pending = []
        series = (HISTORY + LATEST)[-days:]
        for age in reversed(range(1, days)):
            payer = payers[age % len(payers)]
            index = 2048 - age
            ref = f"ADV-{index}"
            whole = series[-age - 1] * 1000 + ((age * 31) % 44) * 20
            parts = [whole * 2 // 5, whole - whole * 2 // 5]
            if age % 3 == 0:
                parts = [whole // 4, whole // 4, whole - whole // 2]
            rows = [
                (amount + (1800 if age in (4, 7) and j == 0 else 0), amount, 0, 0, amount)
                for j, amount in enumerate(parts)
            ]
            run = advice(ref, index, payer, age, rows)
            lines = list(run.lines.all())
            if age == 2:
                paid = parts[0] + 12000
                entry = credit(f"TXN-{index}A", ref, paid, ago(age - 1), payer)
                match(run, entry, lines[0], parts[0])
                match(run, entry, lines[1], 12000)
            elif age == 6:
                credit(f"TXN-{index}A", ref, whole, ago(age), payer)
            else:
                # Some deposits settle the next day. Never infer a match from the date.
                first = parts[0] // 3 if age % 6 not in (0, 4) else parts[0] // 6
                a = credit(f"TXN-{index}A", ref, whole - first, ago(age), payer)
                b = credit(f"TXN-{index}B", ref, first, ago(age - 1), payer)
                match(run, a, lines[0], parts[0] - first)
                match(run, b, lines[0], first)
                for i in range(1, len(lines)):
                    match(run, a, lines[i], parts[i])
            if age == 4:
                q = Issue.objects.get(site=site, kind="allowance", line=lines[0])
                rule = reviews.applicable_rules(q).get()
                reviews.verify_deadline(
                    billing,
                    q,
                    {
                        "version": q.version,
                        "trigger_date": ago(age),
                        "rule": rule.pk,
                        "trigger_proof": "ACK-103",
                    },
                )
                reviews.update_issue(
                    billing,
                    q,
                    {
                        "version": q.version,
                        "state": "submitted",
                        "action": "follow",
                        "next_date": today.isoformat(),
                        "owner": q.owner_id,
                        "deputy": q.deputy_id,
                        "evidence": "FIL-103",
                    },
                )
            pending.append((age, run))

        payer = payers[0]
        run = advice(
            "ADV-2048",
            2048,
            payer,
            0,
            [(32000, 30000, 3000, 0, 27000), (18000, 18000, 1800, -700, 15500)],
        )
        a, b = run.lines.all()
        entry = credit("TXN-2048A", run.ref, 25000, ago(0), payer)
        other = credit("TXN-2048B", run.ref, 17500, ago(0), payer)
        match(run, entry, a, 25000)
        match(run, other, a, 2000)
        match(run, other, b, 15500)
        q = Issue.objects.get(site=site, kind="allowance", line=a)
        reviews.verify_deadline(
            billing,
            q,
            {
                "version": q.version,
                "rule": reviews.applicable_rules(q).get().id,
                "trigger_date": ago(0),
                "trigger_proof": "ACK-2048",
            },
        )
        credit("TXN-2050A", "ADV-2050", 31500, ago(0), payers[1])
        for payer in payers:
            period = ledger.control_values(site, payer, ago(days - 1), ago(0))
            ledger.coverage(
                bank,
                {
                    "payer": payer.pk,
                    "start": ago(days - 1),
                    "end": ago(0),
                    "evidence": "CHK-1001",
                    "line_count": str(period["line_count"]),
                    "advice_total": str(period["advice_total"] // 100),
                    "credit_count": str(period["credit_count"]),
                    "cash_total": str(period["cash_total"] // 100),
                },
            )

        for age, r in pending:
            if age in (2, 6, 7):
                continue
            r.refresh_from_db()
            item = approval.propose_close(billing, r, {"version": r.version, "verified": "yes"})
            if age != 1:
                approval.decide(checker, item, "approve")
        check = (
            Issue.objects.filter(site=site, kind="tax", line__run=run)
            .order_by("line__token")
            .last()
        )
        approval.propose_change(
            bank,
            Approval.Type.RESOLVE,
            check,
            {"version": check.version, "evidence": "TAX-2048B", "outcome": "evidenced"},
        )


class Command(BaseCommand):
    help = "Install fictional demonstrations. Existing sites are never overwritten."

    def handle(self, **opts):
        if not settings.DEMO or Organisation.objects.filter(synthetic=False).exists():
            raise CommandError("Only an isolated demo database can use this command.")
        newsite("Lotus Hospital", "Pune")
        newsite("Sahyadri Day Centre", "Pimpri", days=10)
        self.stdout.write("Synthetic sites ready.")
