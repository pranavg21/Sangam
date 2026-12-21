"""Site is the unit of ownership. A site belongs to exactly one organisation.
Business rows use UUIDs so opaque links do not disclose sequence or volume.
"""

import uuid

from django.conf import settings
from django.db import models as m
from django.db.models import F, Q

User = settings.AUTH_USER_MODEL


class Identity(m.Model):
    id = m.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = m.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Organisation(Identity):
    name = m.CharField(max_length=80)
    synthetic = m.BooleanField(default=False)


class Site(Identity):
    organisation = m.ForeignKey(Organisation, on_delete=m.PROTECT, related_name="sites")
    name = m.CharField(max_length=64)
    city = m.CharField(max_length=50)
    account = m.CharField(max_length=32)
    active = m.BooleanField(default=True)
    frozen = m.BooleanField(default=False)
    legal_hold = m.BooleanField(default=False)
    retired_at = m.DateTimeField(null=True)
    retain_until = m.DateField(null=True)
    last_integrity = m.DateTimeField(null=True)
    last_digest = m.DateTimeField(null=True)

    def __str__(self):
        return self.name


class Membership(Identity):
    class Role(m.TextChoices):
        FINANCE = "finance", "Finance lead"
        ACCOUNTS = "accounts", "Accountant"
        BILLING = "billing", "Billing lead"
        AUDITOR = "auditor", "Read only"

    site = m.ForeignKey(Site, on_delete=m.PROTECT, related_name="members")
    user = m.ForeignKey(User, on_delete=m.PROTECT, related_name="memberships")
    role = m.CharField(max_length=16, choices=Role)
    active = m.BooleanField(default=True)
    valid_until = m.DateTimeField(null=True)
    version = m.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            m.UniqueConstraint(fields=("site", "user"), name="member_per_site"),
            m.UniqueConstraint(fields=("site", "id"), name="membership_scope"),
        ]

    @property
    def name(self):
        return self.user.get_full_name() or self.user.get_username()

    @property
    def initials(self):
        return "".join(part[:1] for part in self.name.split()[:2]).upper()

    def __str__(self):
        return self.name


class Authenticator(Identity):
    user = m.ForeignKey(User, on_delete=m.CASCADE, related_name="keys")
    credential_id = m.BinaryField(unique=True)
    public_key = m.BinaryField()
    counter = m.PositiveBigIntegerField(default=0)
    last_used = m.DateTimeField(null=True)
    label = m.CharField(max_length=26)


class Enrollment(Identity):
    user = m.OneToOneField(User, on_delete=m.CASCADE)
    token_hash = m.CharField(max_length=64, unique=True)
    expires = m.DateTimeField()


class Throttle(m.Model):
    key = m.CharField(max_length=64, primary_key=True)
    start = m.DateTimeField()
    count = m.PositiveIntegerField(default=0)


class AuthLog(Identity):
    principal = m.CharField(max_length=64)
    event = m.CharField(max_length=40)


class Scoped(Identity):
    site = m.ForeignKey(Site, on_delete=m.PROTECT)

    class Meta:
        abstract = True
        constraints = [m.UniqueConstraint(fields=("site", "id"), name="%(class)s_scope")]


class Payer(Scoped):
    code = m.CharField(max_length=18)
    name = m.CharField(max_length=64)
    enabled = m.BooleanField(default=True)
    color = m.CharField(max_length=12, default="blue")

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "code"), name="local_payer_code"),
        ]

    @property
    def display(self):
        return f"{self.name} ({self.code})"

    @property
    def initials(self):
        return "".join(p[0] for p in self.name.split()[:2]).upper()

    def __str__(self):
        return self.name


class Run(Scoped):
    class Status(m.TextChoices):
        REVIEW = "review", "In review"
        READY = "ready", "Awaiting approval"
        CLOSED = "closed", "Closed"
        EXCEPTIONS = "exceptions", "Closed with exceptions"
        VOID = "void", "Voided"

    payer = m.ForeignKey(Payer, on_delete=m.PROTECT, related_name="runs")
    ref = m.CharField(max_length=32)
    decision = m.DateField()
    received = m.DateField()
    line_count = m.PositiveSmallIntegerField()
    gross_control = m.BigIntegerField()
    net_control = m.BigIntegerField()
    source = m.CharField(max_length=32)
    fingerprint = m.CharField(max_length=64)
    entered_by = m.ForeignKey(Membership, on_delete=m.PROTECT)
    status = m.CharField(max_length=16, choices=Status, default=Status.REVIEW)
    version = m.PositiveIntegerField(default=1)
    replaces = m.OneToOneField("self", null=True, on_delete=m.PROTECT, related_name="replacement")

    class Meta(Scoped.Meta):
        ordering = ("-received", "-created")
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "payer", "ref"), name="unique_advice_key"),
            m.UniqueConstraint(fields=("site", "fingerprint"), name="unique_advice_content"),
            m.CheckConstraint(
                condition=Q(line_count__range=(1, 100))
                & Q(gross_control__gte=0)
                & Q(received__gte=F("decision")),
                name="check_advice_control",
            ),
        ]
        indexes = [m.Index(fields=["site", "-received"]), m.Index(fields=["site", "status"])]

    def __str__(self):
        return self.ref


class Claim(Scoped):
    class Basis(m.TextChoices):
        TARIFF = "tariff", "Signed tariff"
        CONTRACT = "contract", "Payer contract"
        PACKAGE = "package", "Package schedule"
        ADJUSTED = "adjusted", "Reviewed correction"
        UNKNOWN = "unknown", "Not confirmed"

    payer = m.ForeignKey(Payer, on_delete=m.PROTECT, related_name="claims")
    token = m.CharField(max_length=32)
    expected = m.BigIntegerField(null=True)
    basis = m.CharField(max_length=18, choices=Basis)
    evidence = m.CharField(max_length=32, blank=True)
    verified_by = m.ForeignKey(Membership, on_delete=m.PROTECT, null=True)
    version = m.PositiveIntegerField(default=1)

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "payer", "token"), name="unique_payer_claim"),
            m.CheckConstraint(
                condition=Q(expected__gte=0) | Q(expected__isnull=True), name="positive_expected"
            ),
        ]

    def __str__(self):
        return self.token


class Line(Scoped):
    class Kind(m.TextChoices):
        INITIAL = "initial", "Initial"
        SUPPLEMENT = "supplement", "Supplement"

    class Reason(m.TextChoices):
        NONE = "none", "None stated"
        TARIFF = "tariff", "Tariff difference"
        PACKAGE = "package", "Package limit"
        QUERY = "query", "Missing evidence"
        EXCLUSION = "exclusion", "Policy exclusion"
        SHORT = "short", "Unexplained"
        OVER = "over", "Overpayment"

    class Adjust(m.TextChoices):
        NONE = "none", "No adjustment"
        OFFSET = "offset", "Prior offset"
        CLAWBACK = "clawback", "Clawback"
        ADDITION = "addition", "Prior credit"

    run = m.ForeignKey(Run, on_delete=m.PROTECT, related_name="lines")
    claim = m.ForeignKey(Claim, on_delete=m.PROTECT, related_name="lines")
    token = m.CharField(max_length=32)
    kind = m.CharField(max_length=12, choices=Kind)
    gross = m.BigIntegerField()
    tax = m.BigIntegerField(default=0)
    adjustment = m.BigIntegerField(default=0)
    adjustment_type = m.CharField(max_length=12, choices=Adjust, default=Adjust.NONE)
    prior = m.ForeignKey("self", on_delete=m.PROTECT, null=True, related_name="offsets")
    evidence = m.CharField(max_length=32, blank=True)
    net = m.BigIntegerField()
    reason = m.CharField(max_length=18, choices=Reason, default=Reason.NONE)

    class Meta(Scoped.Meta):
        ordering = ["token"]
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "run", "token"), name="unique_advice_line"),
            m.UniqueConstraint(fields=("site", "run", "claim"), name="one_case_per_advice"),
            m.CheckConstraint(
                condition=Q(gross__gte=0)
                & Q(tax__gte=0)
                & Q(tax__lte=F("gross"))
                & Q(net=F("gross") - F("tax") + F("adjustment")),
                name="line_bridge",
            ),
            m.CheckConstraint(
                condition=(
                    Q(adjustment=0, adjustment_type="none", prior__isnull=True)
                    | Q(adjustment__gt=0, adjustment_type="addition", prior__isnull=False)
                    | Q(
                        adjustment__lt=0,
                        adjustment_type__in=["clawback", "offset"],
                        prior__isnull=False,
                    )
                ),
                name="adjustment_trace",
            ),
        ]


class Credit(Scoped):
    payer = m.ForeignKey(Payer, on_delete=m.PROTECT, related_name="credits")
    token = m.CharField(max_length=32)
    posted = m.DateField()
    value_date = m.DateField()
    amount = m.BigIntegerField()
    reference = m.CharField(max_length=32, blank=True)
    source = m.CharField(max_length=32)
    entered_by = m.ForeignKey(Membership, on_delete=m.PROTECT)
    voided = m.BooleanField(default=False)
    version = m.PositiveIntegerField(default=1)

    class Meta(Scoped.Meta):
        ordering = ("-posted", "-created")
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "token"), name="unique_cash_key"),
            m.CheckConstraint(condition=~Q(amount=0), name="nonzero_cash"),
        ]
        indexes = [m.Index(fields=["site", "posted"])]


class Allocation(Scoped):
    line = m.ForeignKey(Line, on_delete=m.PROTECT, related_name="allocations")
    credit = m.ForeignKey(Credit, on_delete=m.PROTECT, related_name="allocations")
    amount = m.BigIntegerField()
    maker = m.ForeignKey(Membership, on_delete=m.PROTECT)
    evidence = m.CharField(max_length=32)
    reverses = m.OneToOneField("self", on_delete=m.PROTECT, null=True, related_name="reversal")

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.CheckConstraint(condition=~Q(amount=0), name="nonzero_allocation"),
        ]
        ordering = ("created",)


class Coverage(Scoped):
    payer = m.ForeignKey(Payer, on_delete=m.PROTECT)
    start = m.DateField()
    end = m.DateField()
    line_count = m.PositiveIntegerField()
    advice_total = m.BigIntegerField()
    credit_count = m.PositiveIntegerField()
    cash_total = m.BigIntegerField()
    evidence = m.CharField(max_length=32)
    verifier = m.ForeignKey(Membership, on_delete=m.PROTECT)
    fingerprint = m.CharField(max_length=64)

    class Meta(Scoped.Meta):
        ordering = ("-created",)
        constraints = [
            *Scoped.Meta.constraints,
            m.CheckConstraint(condition=Q(start__lte=F("end")), name="ordered_coverage"),
        ]


class Rule(Scoped):
    class Trigger(m.TextChoices):
        RECEIPT = "receipt", "Receipt of funds"
        ADVICE = "advice", "Advice received"
        DECISION = "decision", "Payer decision"
        QUERY = "query", "Query received"

    class Calendar(m.TextChoices):
        ALL = "all", "Calendar days"
        WORK = "work", "Weekdays minus listed holidays"

    payer = m.ForeignKey(Payer, on_delete=m.PROTECT, related_name="rules")
    version = m.PositiveIntegerField()
    alias = m.CharField(max_length=32)
    clause = m.CharField(max_length=32)
    evidence = m.CharField(max_length=32)
    scope = m.CharField(max_length=16, default="allowance")
    valid_from = m.DateField()
    valid_to = m.DateField(null=True)
    trigger = m.CharField(max_length=16, choices=Trigger)
    days = m.PositiveSmallIntegerField()
    inclusive = m.BooleanField(default=False)
    calendar = m.CharField(max_length=8, choices=Calendar)
    holidays = m.JSONField(default=list)
    cutoff = m.TimeField()
    channel = m.CharField(max_length=16)
    receipt_required = m.BooleanField(default=True)
    maker = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="+")
    approver = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="+", null=True)
    approved_at = m.DateTimeField(null=True)
    superseded_at = m.DateTimeField(null=True)

    class Meta(Scoped.Meta):
        ordering = ("-version",)
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "payer", "version"), name="one_rule_version"),
            m.CheckConstraint(
                condition=Q(days__range=(1, 366))
                & (Q(valid_to__isnull=True) | Q(valid_to__gte=F("valid_from")))
                & ~Q(maker=F("approver")),
                name="rule_limits",
            ),
        ]


class Issue(Scoped):
    class Kind(m.TextChoices):
        ALLOWANCE = "allowance", "Allowance difference"
        CASH = "cash", "Cash outstanding"
        UNAPPLIED = "unapplied", "Unallocated credit"
        TAX = "tax", "Tax verification"
        ADJUSTMENT = "adjustment", "Adjustment check"
        QUERY = "query", "Payer query"

    class State(m.TextChoices):
        REVIEW = "review", "Needs review"
        ASSIGNED = "assigned", "Assigned"
        SUBMITTED = "submitted", "Submitted"
        ANSWERED = "answered", "Answered"
        WAITING = "waiting", "Awaiting cash"
        RESOLVED = "resolved", "Resolved"

    kind = m.CharField(max_length=16, choices=Kind)
    state = m.CharField(max_length=16, choices=State, default=State.REVIEW)
    line = m.ForeignKey(Line, on_delete=m.PROTECT, null=True, related_name="issues")
    credit = m.ForeignKey(Credit, on_delete=m.PROTECT, null=True, related_name="issues")
    owner = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="work")
    deputy = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="cover")
    next_date = m.DateField()
    action = m.CharField(max_length=24, default="verify")
    # An opening reference identifies a query even after replies and resolution.
    # Blank on legacy records where the original reference cannot be proved.
    opening_reference = m.CharField(max_length=32, blank=True, editable=False)
    evidence = m.CharField(max_length=32, blank=True)
    outcome = m.CharField(max_length=24, blank=True)
    amount = m.BigIntegerField(null=True)
    rule = m.ForeignKey(Rule, on_delete=m.PROTECT, null=True)
    trigger_date = m.DateField(null=True)
    due = m.DateTimeField(null=True)
    trigger_proof = m.CharField(max_length=32, blank=True)
    confirmed_by = m.ForeignKey(Membership, on_delete=m.PROTECT, null=True, related_name="+")
    version = m.PositiveIntegerField(default=1)
    updated = m.DateTimeField(auto_now=True)

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.CheckConstraint(condition=~Q(owner=F("deputy")), name="distinct_deputy"),
            m.CheckConstraint(
                condition=(Q(line__isnull=False, credit__isnull=True) & ~Q(kind="unapplied"))
                | Q(credit__isnull=False, line__isnull=True, kind="unapplied"),
                name="issue_origin",
            ),
            m.UniqueConstraint(
                fields=["site", "kind", "line"],
                condition=~Q(kind="query"),
                name="one_exception_per_line",
            ),
            m.UniqueConstraint(fields=["site", "kind", "credit"], name="one_exception_per_credit"),
            m.UniqueConstraint(
                fields=["site", "line", "opening_reference"],
                condition=Q(kind="query") & ~Q(opening_reference=""),
                name="one_query_per_reference",
            ),
        ]
        indexes = [m.Index(fields=["site", "state", "next_date"])]

    @property
    def needs_rule(self):
        return self.kind in (self.Kind.ALLOWANCE, self.Kind.QUERY)

    @property
    def payer(self):
        return self.line.run.payer if self.line_id else self.credit.payer

    @property
    def reference(self):
        return self.line.claim.token if self.line_id else self.credit.token


class Approval(Scoped):
    class Type(m.TextChoices):
        RULE = "rule", "Agreement rule"
        CLOSE = "close", "Settlement close"
        EXPECTATION = "expectation", "Expectation correction"
        REVERSAL = "reversal", "Allocation reversal"
        VOID = "void", "Void bank entry"
        CANCEL = "cancel", "Void advice"
        RESOLVE = "resolve", "Resolve exception"
        ACCESS = "access", "Access change"
        REOPEN = "reopen", "Reopen run"

    kind = m.CharField(max_length=20, choices=Type)
    target = m.UUIDField()
    label = m.CharField(max_length=160)
    payload = m.JSONField(default=dict)
    digest = m.CharField(max_length=64)
    maker = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="requested")
    reviewer = m.ForeignKey(Membership, on_delete=m.PROTECT, related_name="reviewed", null=True)
    state = m.CharField(max_length=12, default="pending")
    reason = m.CharField(max_length=32, blank=True)
    decided_at = m.DateTimeField(null=True)

    class Meta(Scoped.Meta):
        ordering = ("-created",)
        constraints = [
            *Scoped.Meta.constraints,
            m.CheckConstraint(condition=~Q(maker=F("reviewer")), name="different_reviewer"),
            m.UniqueConstraint(
                fields=["site", "kind", "target"], condition=Q(state="pending"), name="one_pending"
            ),
        ]
        indexes = [m.Index(fields=["site", "state"])]


class Close(Scoped):
    run = m.ForeignKey(Run, on_delete=m.PROTECT, related_name="closes")
    approval = m.OneToOneField(Approval, on_delete=m.PROTECT)
    snapshot = m.JSONField()
    digest = m.CharField(max_length=64)

    class Meta(Scoped.Meta):
        ordering = ("-created",)


class Receipt(Scoped):
    operation = m.UUIDField()
    actor = m.ForeignKey(Membership, on_delete=m.PROTECT)
    fingerprint = m.CharField(max_length=64)
    result = m.CharField(max_length=255)

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "operation"), name="once_per_site"),
        ]


class Audit(Scoped):
    actor = m.ForeignKey(Membership, on_delete=m.PROTECT, null=True)
    kind = m.CharField(max_length=48)
    subject = m.UUIDField()
    summary = m.CharField(max_length=160)
    data = m.JSONField(default=dict)
    order = m.PositiveBigIntegerField()
    previous = m.CharField(max_length=64)
    digest = m.CharField(max_length=64)

    class Meta(Scoped.Meta):
        constraints = [
            *Scoped.Meta.constraints,
            m.UniqueConstraint(fields=("site", "order"), name="audit_order"),
        ]
        ordering = ("-order",)
        indexes = [m.Index(fields=["site", "subject", "-order"])]
