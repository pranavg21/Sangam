"""Use the migration identity. Grant independent restricted roles after schema creation."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from psycopg import sql


def check_role(role, c):
    c.execute(
        """SELECT rolsuper OR rolreplication OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolname=current_user
        OR pg_has_role(%s,current_user,'MEMBER') FROM pg_roles WHERE rolname=%s""",
        [role, role],
    )
    info = c.fetchone()
    if not info or info[0]:
        raise CommandError("A separate unprivileged role must already exist.")


def grant(role, *, operations=False):
    with connection.cursor() as c:
        check_role(role, c)
        grants = [
            "GRANT USAGE ON SCHEMA public TO {}",
            "REVOKE CREATE ON SCHEMA public FROM {}",
            "GRANT SELECT ON desk_membership,desk_site,desk_organisation,desk_payer,desk_audit,desk_approval,desk_run,desk_credit,desk_line,desk_close,desk_claim,desk_rule,desk_issue,desk_allocation,desk_coverage,desk_receipt TO {}",
        ]
        if operations:
            grants.extend(
                [
                    "GRANT SELECT (id,is_active) ON auth_user TO {}",
                    "GRANT UPDATE (frozen,last_integrity,last_digest) ON desk_site TO {}",
                    "GRANT SELECT (session_key,expire_date),DELETE ON django_session TO {}",
                    "GRANT SELECT (id,expires),DELETE ON desk_enrollment TO {}",
                    "GRANT SELECT (key,start),DELETE ON desk_throttle TO {}",
                    "GRANT SELECT (id,created),DELETE ON desk_authlog TO {}",
                ]
            )
        else:
            grants.extend(
                [
                    "GRANT SELECT ON auth_user,desk_authenticator,desk_enrollment TO {}",
                    "GRANT UPDATE (last_login,password) ON auth_user TO {}",
                    "GRANT UPDATE (role,active,version) ON desk_membership TO {}",
                    "GRANT UPDATE (status,version) ON desk_run TO {}",
                    "GRANT UPDATE (voided,version) ON desk_credit TO {}",
                    "GRANT UPDATE (approved_at,superseded_at,approver_id) ON desk_rule TO {}",
                    "GRANT UPDATE (expected,basis,evidence,verified_by_id,version) ON desk_claim TO {}",
                    "GRANT UPDATE (reason,state,decided_at,reviewer_id) ON desk_approval TO {}",
                    "GRANT UPDATE (counter,last_used) ON desk_authenticator TO {}",
                    "GRANT INSERT ON desk_audit,desk_line,desk_allocation,desk_coverage,desk_receipt,desk_close,desk_run,desk_credit,desk_rule,desk_claim,desk_approval,desk_authenticator TO {}",
                    "GRANT INSERT,SELECT ON desk_authlog TO {}",
                    "GRANT INSERT,SELECT,UPDATE ON desk_issue,desk_throttle,django_session TO {}",
                    "GRANT DELETE ON django_session,desk_throttle,desk_enrollment TO {}",
                ]
            )
        for statement in grants:
            c.execute(sql.SQL(statement).format(sql.Identifier(role)))


class Command(BaseCommand):
    help = "Grant runtime and optional maintenance permissions to precreated roles."

    def add_arguments(self, p):
        p.add_argument("--operations", action="store_true")

    def handle(self, **options):
        grant(settings.RUNTIME_ROLE)
        if options["operations"]:
            if settings.OPERATIONS_ROLE == settings.RUNTIME_ROLE:
                raise CommandError("Use a separate role for verification.")
            grant(settings.OPERATIONS_ROLE, operations=True)
        self.stdout.write("Runtime permissions applied.")
