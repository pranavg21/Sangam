import json
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from desk.services.assurance import verify
from desk.services.base import workspace

from .conftest import advice, using_ops


def test_restore_requires_exact_roster_and_digest(sites, tmp_path):
    proof = tmp_path / "heads"
    rows = []
    for d in sites:
        with workspace(d.site, write=True):
            advice(d)
            rows.append(verify(d.site))

    def write(items):
        proof.write_text("".join(json.dumps(i) + "\n" for i in items))

    def check(later=False):
        with using_ops():
            call_command("verify_restore", manifest=str(proof), allow_later=later)

    write(rows)
    check()
    write(rows[:1])
    with pytest.raises(CommandError, match="roster"):
        check()
    write([rows[0], rows[0]])
    with pytest.raises(CommandError, match="clean"):
        check()
    write([dict(rows[0], digest="0" * 64), rows[1]])
    with pytest.raises(CommandError, match="Digest"):
        check()
    write(rows)
    with workspace(sites[0].site, write=True):
        advice(sites[0], "2")
    with pytest.raises(CommandError, match="trusted history"):
        check()
    check(later=True)
    write([dict(rows[0], digest="0" * 64), rows[1]])
    with pytest.raises(CommandError, match="trusted history"):
        check(later=True)


def test_infrastructure_separates_privileges():
    primary = json.loads((Path(__file__).resolve().parents[1] / "ops" / "primary.json").read_text())
    resources = primary["Resources"]
    assert resources["Service"]["Condition"] == "Live"
    assert primary["Parameters"]["StartService"]["Default"] == "no"
    for name in ("Web", "Release", "Verify"):
        task = resources[name + "Task"]["Properties"]
        assert task["ExecutionRoleArn"]["Fn::GetAtt"][0] == name + "Exec"
        assert {"Name": "tmp"} in task["Volumes"]
        container = task["ContainerDefinitions"][0]
        assert container["ReadonlyRootFilesystem"] and container["User"] == "10001:10001"
        assert {"SourceVolume": "tmp", "ContainerPath": "/tmp", "ReadOnly": False} in container[
            "MountPoints"
        ]
        credentials = {s["Name"]: s["ValueFrom"] for s in container["Secrets"]}
        if name != "Release":
            assert all(v.get("Ref") not in ("Database", None) for v in credentials.values())
            assert "SANGAM_JOB_SECRET" not in credentials and "SANGAM_APP_SECRET" not in credentials
        assert ("TaskRoleArn" in task) == (name == "Verify")
    edge_attrs = {
        item["Key"]: item["Value"]
        for item in resources["Edge"]["Properties"]["LoadBalancerAttributes"]
    }
    assert edge_attrs["routing.http.xff_header_processing.mode"] == "append"
    recovery = json.loads(
        (Path(__file__).resolve().parents[1] / "ops" / "recovery.json").read_text()
    )
    vault_lock = recovery["Resources"]["Vault"]["Properties"]["LockConfiguration"]
    assert vault_lock["MinRetentionDays"] >= 1
    assert vault_lock["ChangeableForDays"]["Fn::If"] == [
        "ComplianceApproved",
        3,
        {"Ref": "AWS::NoValue"},
    ]
    assert "Default" not in recovery["Parameters"]["LockMode"]
    assert recovery["Conditions"]["ComplianceApproved"]["Fn::Equals"] == [
        {"Ref": "LockMode"},
        "confirmed-compliance",
    ]
    alarm = resources["CopyFailed"]["Properties"]
    select, split = alarm["Dimensions"][0]["Value"]["Fn::Select"]
    delimiter, source = split["Fn::Split"]
    assert source == {"Ref": "CopyVault"}
    sample = "arn:aws:backup:ap-south-1:000000000000:backup-vault:recovery"
    assert sample.split(delimiter)[select] == "recovery"
    assert resources["BackupMissing"]["Properties"]["Dimensions"][0]["Value"] == {
        "Ref": "SnapshotVault"
    }
    missing = recovery["Resources"]["CopyMissing"]["Properties"]
    assert missing["MetricName"] == "NumberOfCopyJobsCompleted"
    assert missing["Dimensions"][0]["Value"] == {"Ref": "Vault"}
    assert missing["TreatMissingData"] == "breaching"
    assert recovery["Parameters"]["MinLockDays"]["MinValue"] >= 1
    write_policy = recovery["Resources"]["WriteOnly"]["Properties"]["PolicyDocument"]["Statement"][
        1
    ]["Fn::If"][1]
    assert write_policy["Condition"]["NumericGreaterThanEquals"][
        "s3:object-lock-remaining-retention-days"
    ] == {"Ref": "MinLockDays"}
    assert resources["WebTask"]["Properties"]["Cpu"] == "512"
    for alarm in ("BackupMissing", "DbConnections", "EcsCpu", "EcsMemory"):
        assert alarm in resources
    db = resources["Database"]["Properties"]
    assert (
        db["StorageEncrypted"]
        and db["MultiAZ"]
        and db["DeletionProtection"]
        and not db["PubliclyAccessible"]
    )
    assert not any(r["Type"] == "AWS::EC2::NatGateway" for r in resources.values())
    for r in resources.values():
        if (
            r["Type"] == "AWS::EC2::Route"
            and r["Properties"].get("DestinationCidrBlock") == "0.0.0.0/0"
        ):
            assert r["Properties"]["RouteTableId"] == {"Ref": "PublicTable"}
