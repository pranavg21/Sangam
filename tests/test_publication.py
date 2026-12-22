import json
import os
import subprocess

import pytest

from tools import check_release


@pytest.fixture
def release_index(tmp_path, monkeypatch):
    # Keep the test repository isolated even when launched from a Git hook.
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)

    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "--quiet")
    files = sorted(check_release.INVENTORY | {"manage.py"})
    for name in files:
        (tmp_path / name).write_bytes((check_release.ROOT / name).read_bytes())
    git("add", "--", *files)
    monkeypatch.setattr(check_release, "ROOT", tmp_path)
    return git


def test_release_checks_staged_inventory_in_both_directions(release_index, tmp_path):
    path = tmp_path / "sbom.cdx.json"
    original = path.read_bytes()
    stale = json.loads(original)
    stale["metadata"]["component"]["version"] = "0.0.0"
    path.write_text(json.dumps(stale))
    assert check_release.main() == 0
    release_index("add", "--", path.name)
    path.write_bytes(original)
    assert check_release.main() == 1
    release_index("add", "--", path.name)
    assert check_release.main() == 0
    lock = tmp_path / "uv.lock"
    version = json.loads(original)["metadata"]["component"]["version"]
    lock.write_text(lock.read_text().replace(f'version = "{version}"', 'version = "0.0.0"'))
    release_index("add", "--", lock.name)
    assert check_release.main() == 1


def test_release_rejects_private_files_and_malformed_inventory(release_index, tmp_path, capsys):
    names = ["desk.pgpass", "local-credentials.json", "user-invite.txt", "AUDIT.md"]
    for name in [*names, "uv.lock"]:
        (tmp_path / name).write_text("fictional-private-content")
    release_index("add", "--force", "--", *names, "uv.lock")
    assert check_release.main() == 1
    errors = capsys.readouterr().err
    assert all(name in errors for name in names)
    assert "Cannot read the staged" in errors
    assert "fictional-private-content" not in errors
