"""Plan, request or check one approved AWS Backup copy, from the recovery account only.

This utility never chooses the source recovery point for you. It never changes a vault,
a policy, a key or the originating database. All AWS activity requires a deliberate CLI run.
"""

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import boto3
from botocore.exceptions import BotoCoreError, ClientError

SOURCE = "ap-south-1"
DESTINATION = "ap-south-2"


def require(condition, explanation):
    if not condition:
        raise ValueError(explanation)


def validate(p):
    name = r"[a-zA-Z0-9_-]{2,50}"
    account = p.account
    require(re.fullmatch(r"[0-9]{12}", account), "Supply the recovery account number.")
    require(
        re.fullmatch(name, p.source) and re.fullmatch(name, p.destination), "Check vault names."
    )
    require(
        re.fullmatch(rf"arn:aws:iam::{account}:role/[-A-Za-z0-9_/.+=,@]{{1,192}}", p.role),
        "Select an approved copy role inside the recovery account.",
    )
    require(
        re.fullmatch(
            rf"arn:aws:(rds:{SOURCE}:{account}:snapshot|backup:{SOURCE}:{account}:recovery-point):[-0-9a-zA-Z_:.]+",
            p.point,
        ),
        "Use a recovery-account Mumbai snapshot, never a production-account ARN.",
    )
    require(
        re.fullmatch(rf"arn:aws:rds:{SOURCE}:[0-9]{{12}}:db:[a-zA-Z0-9-]+", p.resource),
        "Provide the exact expected source database ARN.",
    )
    require(1 <= p.days <= 3650, "Enter the authorised retention in days.")
    require(1 <= p.max_hours <= 168, "Set the approved source freshness limit from 1 to 168 hours.")
    require(not (p.execute and p.job), "Choose either a copy request or readback.")


def links(p):
    validate(p)
    session = boto3.session.Session(region_name=SOURCE)
    return SimpleNamespace(
        sts=session.client("sts"),
        source=session.client("backup", region_name=SOURCE),
        destination=session.client("backup", region_name=DESTINATION),
    )


def key_is_local(arn, region, account):
    return (arn or "").startswith(f"arn:aws:kms:{region}:{account}:key/")


def inspect_point(client, vault, name, point, resource=None):
    record = client.describe_recovery_point(BackupVaultName=name, RecoveryPointArn=point)
    require(
        record.get("BackupVaultArn") == vault
        and record.get("RecoveryPointArn") == point
        and record.get("ResourceType") == "RDS"
        and record.get("IsEncrypted") is True
        and record.get("Status") in ("AVAILABLE", "COMPLETED")
        and (resource is None or record.get("ResourceArn") == resource),
        "Reconcile recovery point, status, encryption, vault and database identity.",
    )
    return record


def process(p, clients, now=None):
    validate(p)
    now = now or datetime.now(UTC)
    require(clients.sts.get_caller_identity()["Account"] == p.account, "Wrong recovery account.")
    src = f"arn:aws:backup:{SOURCE}:{p.account}:backup-vault:{p.source}"
    dst = f"arn:aws:backup:{DESTINATION}:{p.account}:backup-vault:{p.destination}"
    vault = clients.destination.describe_backup_vault(BackupVaultName=p.destination)
    require(
        vault.get("BackupVaultArn") == dst
        and key_is_local(vault.get("EncryptionKeyArn"), DESTINATION, p.account)
        and vault.get("VaultState", "AVAILABLE") == "AVAILABLE",
        "Destination must be the active recovery vault with its own local KMS key.",
    )
    if p.job:
        job = clients.source.describe_copy_job(CopyJobId=p.job)["CopyJob"]
        require(
            job.get("SourceBackupVaultArn") == src
            and job.get("SourceRecoveryPointArn") == p.point
            and job.get("DestinationBackupVaultArn") == dst
            and job.get("ResourceType") == "RDS"
            and job.get("ResourceArn") == p.resource
            and job.get("IamRoleArn") == p.role
            and job.get("AccountId") == p.account,
            "Job is outside the expected copy scope.",
        )
        require(
            job.get("State") == "COMPLETED", "Copy not complete. Check job state before retrying."
        )
        point = job["DestinationRecoveryPointArn"]
        require(
            point.startswith(
                (
                    f"arn:aws:rds:{DESTINATION}:{p.account}:snapshot:",
                    f"arn:aws:backup:{DESTINATION}:{p.account}:recovery-point:",
                )
            ),
            "Unexpected destination point.",
        )
        target = inspect_point(clients.destination, dst, p.destination, point)
        require(
            key_is_local(target.get("EncryptionKeyArn"), DESTINATION, p.account)
            and target.get("Lifecycle", {}).get("DeleteAfterDays") == p.days,
            "Check destination encryption and retention before counting this copy.",
        )
        return {
            "result": "copy_metadata_verified",
            "job": p.job,
            "point": point,
            "restore_test_required": True,
        }

    source = inspect_point(clients.source, src, p.source, p.point, p.resource)
    age = (now - source["CreationDate"]).total_seconds()
    require(0 <= age <= p.max_hours * 3600, "Source creation is outside the approved window.")
    require(
        key_is_local(source.get("EncryptionKeyArn"), SOURCE, p.account),
        "Confirm the recovery account owns the Mumbai encryption key.",
    )
    require(
        vault.get("MinRetentionDays", 1) <= p.days <= vault.get("MaxRetentionDays", 3650),
        "Retention is outside destination limits.",
    )
    ticket = hashlib.sha256(f"{p.point}|{dst}|{p.role}|{p.days}".encode()).hexdigest()[:40]
    request = dict(
        RecoveryPointArn=p.point,
        SourceBackupVaultName=p.source,
        DestinationBackupVaultArn=dst,
        IamRoleArn=p.role,
        IdempotencyToken=ticket,
        Lifecycle={"DeleteAfterDays": p.days},
    )
    if not p.execute:
        return {"result": "plan_only", "request": request}
    job = clients.source.start_copy_job(**request)
    return {"result": "requested", "job": job["CopyJobId"], "readback_required": True}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for field in ("account", "source", "destination", "role", "point", "resource"):
        ap.add_argument("--" + field, required=True)
    ap.add_argument("--days", type=int, required=True)
    ap.add_argument("--max-hours", type=int, required=True)
    actions = ap.add_mutually_exclusive_group()
    actions.add_argument(
        "--execute", action="store_true", help="Request the paid copy after approval."
    )
    actions.add_argument("--job", help="Validate a completed copy job and destination metadata.")
    p = ap.parse_args()
    try:
        print(json.dumps(process(p, links(p)), indent=2))
    except (BotoCoreError, ClientError, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(
            str(exc)
            if isinstance(exc, ValueError)
            else "Operation unverified. Check the account and job in the authorised console."
        ) from None


if __name__ == "__main__":
    main()
