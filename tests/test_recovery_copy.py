"""No AWS credentials, endpoints or network access. Exercise operator decisions with fixtures."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools.copy_recovery import process

ACCOUNT = "123456789012"
NOW = datetime(2026, 12, 16, 8, 0, tzinfo=UTC)
SRC = f"arn:aws:backup:ap-south-1:{ACCOUNT}:backup-vault:replica"
DST = f"arn:aws:backup:ap-south-2:{ACCOUNT}:backup-vault:second"
POINT = f"arn:aws:rds:ap-south-1:{ACCOUNT}:snapshot:awsbackup:test"
COPIED = f"arn:aws:rds:ap-south-2:{ACCOUNT}:snapshot:awsbackup:test"
RESOURCE = "arn:aws:rds:ap-south-1:000000000001:db:test"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/test"
KEY = f"arn:aws:kms:ap-south-1:{ACCOUNT}:key/key"
DR_KEY = f"arn:aws:kms:ap-south-2:{ACCOUNT}:key/other-key"


def setup():
    opts = SimpleNamespace(
        account=ACCOUNT,
        source="replica",
        destination="second",
        role=ROLE,
        point=POINT,
        resource=RESOURCE,
        days=30,
        max_hours=18,
        execute=False,
        job=None,
    )
    clients = SimpleNamespace(sts=Mock(), source=Mock(), destination=Mock())
    clients.sts.get_caller_identity.return_value = {"Account": ACCOUNT}
    clients.destination.describe_backup_vault.return_value = dict(
        BackupVaultArn=DST, EncryptionKeyArn=DR_KEY, VaultState="AVAILABLE", MinRetentionDays=10
    )
    record = dict(
        BackupVaultArn=SRC,
        RecoveryPointArn=POINT,
        ResourceArn=RESOURCE,
        ResourceType="RDS",
        Status="COMPLETED",
        CreationDate=NOW - timedelta(hours=3),
        IsEncrypted=True,
        EncryptionKeyArn=KEY,
    )
    clients.source.describe_recovery_point.return_value = record
    clients.source.start_copy_job.return_value = {"CopyJobId": "test-job"}
    clients.source.describe_copy_job.return_value = {
        "CopyJob": dict(
            AccountId=ACCOUNT,
            SourceBackupVaultArn=SRC,
            SourceRecoveryPointArn=POINT,
            DestinationBackupVaultArn=DST,
            DestinationRecoveryPointArn=COPIED,
            ResourceArn=RESOURCE,
            ResourceType="RDS",
            IamRoleArn=ROLE,
            State="COMPLETED",
        )
    }
    clients.destination.describe_recovery_point.return_value = dict(
        record,
        BackupVaultArn=DST,
        RecoveryPointArn=COPIED,
        EncryptionKeyArn=DR_KEY,
        Lifecycle=dict(DeleteAfterDays=30),
    )
    return opts, clients


def test_no_copy_before_approval_and_repeatable_token():
    p, c = setup()
    plan = process(p, c, NOW)
    c.source.start_copy_job.assert_not_called()
    assert plan["result"] == "plan_only"
    p.execute = True
    assert process(p, c, NOW)["readback_required"]
    c.source.start_copy_job.assert_called_once_with(**plan["request"])
    assert plan["request"]["DestinationBackupVaultArn"] == DST
    assert plan["request"]["Lifecycle"]["DeleteAfterDays"] == 30
    assert plan["request"]["IdempotencyToken"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("Status", "PARTIAL"),
        ("IsEncrypted", False),
        ("ResourceArn", "unknown"),
        ("ResourceType", "EC2"),
        ("CreationDate", NOW - timedelta(hours=19)),
        ("EncryptionKeyArn", DR_KEY),
    ],
)
def test_invalid_source_blocks_request(field, value):
    p, c = setup()
    p.execute = True
    c.source.describe_recovery_point.return_value[field] = value
    with pytest.raises(ValueError):
        process(p, c, NOW)
    c.source.start_copy_job.assert_not_called()


def test_other_account_and_wrong_vault_blocked():
    p, c = setup()
    p.execute = True
    c.sts.get_caller_identity.return_value["Account"] = "000000000001"
    with pytest.raises(ValueError, match="Wrong recovery"):
        process(p, c, NOW)
    c.sts.get_caller_identity.return_value["Account"] = ACCOUNT
    c.destination.describe_backup_vault.return_value["BackupVaultArn"] = SRC
    with pytest.raises(ValueError, match="Destination"):
        process(p, c, NOW)
    c.source.start_copy_job.assert_not_called()


def test_readback_requires_finished_job_and_encrypted_retained_target():
    p, c = setup()
    p.job = "test-job"
    result = process(p, c, NOW)
    assert result["restore_test_required"] and result["point"] == COPIED
    c.source.describe_copy_job.return_value["CopyJob"]["State"] = "RUNNING"
    with pytest.raises(ValueError, match="not complete"):
        process(p, c, NOW)
    c.source.describe_copy_job.return_value["CopyJob"]["State"] = "COMPLETED"
    c.destination.describe_recovery_point.return_value["Lifecycle"]["DeleteAfterDays"] = 7
    with pytest.raises(ValueError, match="retention"):
        process(p, c, NOW)
    c.source.start_copy_job.assert_not_called()
