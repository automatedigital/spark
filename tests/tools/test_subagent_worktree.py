"""Exercise worktree ownership against real temporary Git repositories."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.spark_constants import get_spark_home
from tools import subagent_worktree as worktrees
from tools.subagent_worktree import (
    WorktreeIsolationError,
    cleanup_subagent_worktree,
    create_subagent_worktree,
    finish_subagent_worktree,
    get_subagent_worktree,
    list_retained_worktrees,
)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path):
    directory = tmp_path / "parent repo"
    directory.mkdir()
    git(directory, "init", "-q")
    git(directory, "config", "user.email", "fixture@example.invalid")
    git(directory, "config", "user.name", "Fixture")
    (directory / "same.txt").write_text("committed baseline\n")
    git(directory, "add", "same.txt")
    git(directory, "commit", "-qm", "fixture baseline")
    return directory


def test_parallel_children_get_committed_baseline_without_changing_parent(repo):
    (repo / "same.txt").write_text("parent unsaved work\n")
    (repo / "untracked.txt").write_text("parent only")
    git(repo, "add", "same.txt")
    original_status = git(repo, "status", "--porcelain")
    first = create_subagent_worktree(repo, "child-one")
    second = create_subagent_worktree(repo, "child-two")
    assert first.path != second.path
    for record in (first, second):
        assert (Path(record.path) / "same.txt").read_text() == "committed baseline\n"
        assert not (Path(record.path) / "untracked.txt").exists()
        assert git(record.path, "rev-parse", "HEAD") == record.base_commit
    (Path(first.path) / "same.txt").write_text("first child")
    (Path(second.path) / "same.txt").write_text("second child")
    assert (repo / "same.txt").read_text() == "parent unsaved work\n"
    assert git(repo, "status", "--porcelain") == original_status
    assert get_subagent_worktree("child-one") == first


def test_cleanup_requires_terminal_and_clean_and_preserves_commit(repo):
    record = create_subagent_worktree(repo, "clean-child")
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "active"
    finish_subagent_worktree(record.run_id)
    result = cleanup_subagent_worktree(record.run_id)
    assert result["removed"] is True
    assert not Path(record.path).exists()
    assert get_subagent_worktree(record.run_id) is None
    assert git(repo, "rev-parse", record.branch) == record.base_commit

    record = create_subagent_worktree(repo, "committed-child")
    (Path(record.path) / "same.txt").write_text("useful child work")
    git(record.path, "commit", "-qam", "child result")
    finish_subagent_worktree(record.run_id)
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "committed"
    assert Path(record.path).exists()


def test_cleanup_preserves_dirty_ignored_and_changed_branch(repo):
    record = create_subagent_worktree(repo, "dirty-child")
    (Path(record.path) / "precious.txt").write_text("untracked result")
    finish_subagent_worktree(record.run_id)
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "dirty"
    (Path(record.path) / "precious.txt").unlink()
    git(record.path, "switch", "-qc", "feat/other-child-work")
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "branch_changed"
    assert Path(record.path).exists()


def test_unsupported_backend_and_invalid_identity_do_not_fall_back(repo):
    before = git(repo, "worktree", "list", "--porcelain")
    for backend in ("ssh", "docker", "modal"):
        with pytest.raises(WorktreeIsolationError, match="unsupported"):
            create_subagent_worktree(repo, "remote-child", backend=backend)
    for identifier in ("../escape", "-option", "child/branch", "", "x" * 100):
        with pytest.raises(WorktreeIsolationError, match="run ID"):
            create_subagent_worktree(repo, identifier)
    with pytest.raises(WorktreeIsolationError, match="hexadecimal"):
        create_subagent_worktree(repo, "bad-commit", base_commit="--upload-pack=unsafe")
    assert git(repo, "worktree", "list", "--porcelain") == before


def test_collision_does_not_overwrite_existing_checkout_or_branch(repo):
    record = create_subagent_worktree(repo, "existing")
    (Path(record.path) / "result").write_text("retain")
    with pytest.raises(WorktreeIsolationError, match="already exists"):
        create_subagent_worktree(repo, "existing")
    assert (Path(record.path) / "result").read_text() == "retain"
    git(repo, "branch", "feat/subagent-collision")
    with pytest.raises(WorktreeIsolationError):
        create_subagent_worktree(repo, "collision")
    assert not (get_spark_home() / "subagent-worktrees/checkouts/collision").exists()


def test_setup_failure_and_success_record_actual_child_directory(repo):
    with pytest.raises(WorktreeIsolationError, match="Setup failed; worktree retained"):
        create_subagent_worktree(repo, "failed-setup", setup_commands=[
            [sys.executable, "-c", "from pathlib import Path; Path('setup-evidence').write_text('kept'); raise SystemExit(7)"]
        ])
    failed = get_subagent_worktree("failed-setup")
    assert failed.setup_status == "failed"
    assert failed.active is False
    assert (Path(failed.path) / "setup-evidence").read_text() == "kept"
    assert cleanup_subagent_worktree(failed.run_id)["reason"] == "dirty"

    good = create_subagent_worktree(repo, "good-setup", setup_commands=[
        [sys.executable, "-c", "from pathlib import Path; Path('setup-result').write_text(str(Path.cwd()))"]
    ])
    assert good.setup_status == "completed"
    assert (Path(good.path) / "setup-result").read_text() == good.path
    assert not (repo / "setup-result").exists()


def test_cleanup_retains_on_inspection_failure_or_metadata_mismatch(repo):
    record = create_subagent_worktree(repo, "inspect-child")
    finish_subagent_worktree(record.run_id)
    git(repo, "worktree", "lock", record.path)
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "inspection_failed"
    assert Path(record.path).exists()
    target = get_spark_home() / "subagent-worktrees/inspect-child.json"
    value = json.loads(target.read_text())
    value["path"] = str(repo)
    target.write_text(json.dumps(value))
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "ownership_mismatch"
    assert (repo / "same.txt").exists()


def test_profile_boundaries_and_non_git_fail_explicitly(repo, tmp_path, monkeypatch):
    record = create_subagent_worktree(repo, "profile-child")
    monkeypatch.setenv("SPARK_HOME", str(tmp_path / "other-profile"))
    assert get_subagent_worktree(record.run_id) is None
    plain = tmp_path / "not-git"
    plain.mkdir()
    with pytest.raises(WorktreeIsolationError):
        create_subagent_worktree(plain, "not-git-child")


def test_concurrent_creation_and_metadata_survive_reopen(repo):
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda name: create_subagent_worktree(repo, name),
                                [f"parallel-{index}" for index in range(8)]))
    for record in records:
        assert get_subagent_worktree(record.run_id) == record
        assert cleanup_subagent_worktree(record.run_id)["reason"] == "active"
    assert len({record.path for record in records}) == 8


def test_concurrent_processes_share_repository_worktree_lock(repo):
    def create(index):
        return json.loads(subprocess.check_output([
            sys.executable, "-c",
            "import json, sys; from tools.subagent_worktree import create_subagent_worktree; "
            "print(json.dumps(create_subagent_worktree(sys.argv[1], sys.argv[2]).as_dict()))",
            str(repo), f"process-{index}",
        ], text=True))

    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(create, range(4)))
    assert len({record["path"] for record in records}) == 4
    for record in records:
        assert git(record["path"], "rev-parse", "HEAD") == record["base_commit"]
        assert get_subagent_worktree(record["run_id"]).as_dict() == record


@pytest.mark.slow
def test_setup_timeout_retains_metadata_and_partial_output(repo):
    with pytest.raises(WorktreeIsolationError, match="Setup failed; worktree retained"):
        create_subagent_worktree(repo, "timed-out", setup_timeout=1, setup_commands=[
            [sys.executable, "-c", "from pathlib import Path; import time; Path('partial').write_text('kept'); time.sleep(10)"]
        ])
    record = get_subagent_worktree("timed-out")
    assert record.setup_status == "failed"
    assert (Path(record.path) / "partial").read_text() == "kept"
    assert cleanup_subagent_worktree(record.run_id)["reason"] == "dirty"


def test_failed_save_after_git_add_is_discoverable_on_restart(repo, monkeypatch):
    checkout = get_spark_home() / "subagent-worktrees/checkouts/interrupted"
    save = worktrees._save

    def fail_after_add(record):
        if checkout.exists():
            raise OSError("simulated disk full")
        save(record)

    monkeypatch.setattr(worktrees, "_save", fail_after_add)
    with pytest.raises(WorktreeIsolationError, match="metadata save failed"):
        create_subagent_worktree(repo, "interrupted")

    assert str(checkout) in git(repo, "worktree", "list", "--porcelain")
    assert git(repo, "status", "--porcelain") == ""
    with pytest.raises(WorktreeIsolationError, match="already exists"):
        create_subagent_worktree(repo, "interrupted")
    result = cleanup_subagent_worktree("interrupted")
    assert result["removed"] is False
    assert result["reason"] == "incomplete"
    record = get_subagent_worktree("interrupted")
    assert record.path == str(checkout)
    assert record.repository == str(repo.resolve())
    assert record.branch == "feat/subagent-interrupted"
    assert record.base_commit == git(repo, "rev-parse", "HEAD")
    assert record.creation_status == "creating"
    with pytest.raises(WorktreeIsolationError, match="incomplete"):
        finish_subagent_worktree("interrupted")
    reopened = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import json; from tools.subagent_worktree import list_retained_worktrees; "
            "print(json.dumps(list_retained_worktrees()))",
        ],
        text=True,
    )
    assert json.loads(reopened) == [{"worktree": record.as_dict(), "reason": "incomplete"}]
    assert checkout.is_dir()


def test_failed_reservation_never_runs_git_add(repo, monkeypatch):
    before = git(repo, "worktree", "list", "--porcelain")

    def fail(record):
        raise OSError("disk full")

    monkeypatch.setattr(worktrees, "_save", fail)
    with pytest.raises(WorktreeIsolationError, match="Git add not started"):
        create_subagent_worktree(repo, "disk-full")
    assert git(repo, "worktree", "list", "--porcelain") == before
    assert not git(repo, "branch", "--list", "feat/subagent-disk-full")
    assert list_retained_worktrees() == []


def test_interrupted_before_add_and_rejected_branch_remain_distinct(repo, monkeypatch):
    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(worktrees, "_repository_lock", interrupt)
        with pytest.raises(KeyboardInterrupt):
            create_subagent_worktree(repo, "before")
    git(repo, "branch", "feat/subagent-collision")
    with pytest.raises(WorktreeIsolationError):
        create_subagent_worktree(repo, "collision")
    assert get_subagent_worktree("before").creation_status == "creating"
    assert get_subagent_worktree("collision").creation_status == "failed"
    assert [item["reason"] for item in list_retained_worktrees()] == ["missing", "missing"]
    for run_id in ("before", "collision"):
        assert cleanup_subagent_worktree(run_id)["reason"] == "incomplete"
        with pytest.raises(WorktreeIsolationError, match="already exists"):
            create_subagent_worktree(repo, run_id)
    assert git(repo, "rev-parse", "feat/subagent-collision") == git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("ignored", "dirty"),
        ("tracked", "dirty"),
        ("commit", "committed"),
        ("branch", "branch_changed"),
        ("moved", "missing"),
        ("replacement", "ownership_mismatch"),
        ("clean", "incomplete"),
    ],
)
def test_interrupted_setup_discovery_is_read_only(repo, monkeypatch, tmp_path, change, reason):
    def interrupt(command, directory, timeout):
        raise KeyboardInterrupt

    monkeypatch.setattr(worktrees, "_run_setup", interrupt)
    with pytest.raises(KeyboardInterrupt):
        create_subagent_worktree(repo, "child", setup_commands=[["unused"]])
    record = get_subagent_worktree("child")
    assert record.setup_status == "running"
    checkout = Path(record.path)
    retained = checkout
    if change == "ignored":
        exclude = repo / ".git/info/exclude"
        with exclude.open("a") as stream:
            stream.write("\nprecious.txt\n")
        (checkout / "precious.txt").write_text("ignored work")
        assert git(checkout, "status", "--porcelain") == ""
    elif change in ("tracked", "commit"):
        (checkout / "same.txt").write_text("child work")
        if change == "commit":
            git(checkout, "commit", "-qam", "keep this commit")
    elif change == "branch":
        git(checkout, "switch", "-qc", "feat/changed")
    elif change in ("moved", "replacement"):
        retained = checkout.rename(tmp_path / "moved")
        if change == "replacement":
            checkout.mkdir()
            (checkout / "unknown").write_text("unowned")
    registrations = git(repo, "worktree", "list", "--porcelain")
    metadata = get_spark_home() / "subagent-worktrees/child.json"
    before = metadata.read_bytes()
    assert list_retained_worktrees() == [{"worktree": record.as_dict(), "reason": reason}]
    with pytest.raises(WorktreeIsolationError, match="incomplete"):
        finish_subagent_worktree("child")
    assert cleanup_subagent_worktree("child")["removed"] is False
    assert metadata.read_bytes() == before
    assert registrations == git(repo, "worktree", "list", "--porcelain")
    assert retained.is_dir()
    if change == "ignored":
        assert (checkout / "precious.txt").read_text() == "ignored work"
    if change in ("tracked", "commit"):
        assert (checkout / "same.txt").read_text() == "child work"
    if change == "replacement":
        assert (checkout / "unknown").read_text() == "unowned"


def test_final_save_failure_keeps_setup_evidence_and_never_replays(repo, monkeypatch):
    save = worktrees._save

    def fail_completed(record):
        if record.setup_status == "completed":
            raise OSError("disk full")
        save(record)

    monkeypatch.setattr(worktrees, "_save", fail_completed)
    setup = [[sys.executable, "-c", "open('output', 'a').write('once')"]]
    with pytest.raises(WorktreeIsolationError, match="metadata save failed"):
        create_subagent_worktree(repo, "final", setup_commands=setup)
    record = get_subagent_worktree("final")
    assert record.setup_status == "running"
    assert list_retained_worktrees()[0]["reason"] == "dirty"
    with pytest.raises(WorktreeIsolationError, match="already exists"):
        create_subagent_worktree(repo, "final", setup_commands=setup)
    assert cleanup_subagent_worktree("final")["reason"] == "incomplete"
    assert (Path(record.path) / "output").read_text() == "once"


def test_legacy_orphan_is_visible_but_never_adopted(repo):
    record = create_subagent_worktree(repo, "orphan")
    (get_spark_home() / "subagent-worktrees/orphan.json").unlink()
    assert list_retained_worktrees() == [
        {"run_id": "orphan", "path": record.path, "reason": "unowned"}
    ]
    assert cleanup_subagent_worktree("orphan")["reason"] == "unowned"
    with pytest.raises(WorktreeIsolationError, match="already exists"):
        create_subagent_worktree(repo, "orphan")
    assert Path(record.path).is_dir()


def test_concurrent_same_run_across_repositories_has_one_owner(repo, tmp_path):
    other = tmp_path / "other"
    git(repo, "clone", "-q", "--local", str(repo), str(other))

    def create(parent):
        try:
            return create_subagent_worktree(parent, "duplicate")
        except WorktreeIsolationError as exc:
            assert "already exists" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        owners = [owner for owner in pool.map(create, [repo, other]) if owner]
    assert owners == [get_subagent_worktree("duplicate")]
    loser = other if owners[0].repository == str(repo) else repo
    assert not git(loser, "branch", "--list", owners[0].branch)
    assert cleanup_subagent_worktree("duplicate")["reason"] == "active"


def test_cleanup_preserves_ignored_files_and_missing_legacy_checkout(repo, tmp_path):
    record = create_subagent_worktree(repo, "legacy")
    metadata = get_spark_home() / "subagent-worktrees/legacy.json"
    legacy = record.as_dict()
    del legacy["creation_status"]
    metadata.write_text(json.dumps(legacy))
    finish_subagent_worktree("legacy")
    with (repo / ".git/info/exclude").open("a") as stream:
        stream.write("\nprecious.txt\n")
    checkout = Path(record.path)
    (checkout / "precious.txt").write_text("ignored work")
    assert cleanup_subagent_worktree("legacy")["reason"] == "dirty"
    moved = checkout.rename(tmp_path / "moved")
    assert cleanup_subagent_worktree("legacy")["reason"] == "missing"
    assert metadata.exists()
    assert (moved / "precious.txt").read_text() == "ignored work"


def test_cleanup_refuses_foreign_checkout_with_same_branch_and_commit(repo, tmp_path):
    record = create_subagent_worktree(repo, "foreign")
    finish_subagent_worktree("foreign")
    moved = Path(record.path).rename(tmp_path / "moved")
    other = tmp_path / "other"
    git(repo, "clone", "-q", "--local", str(repo), str(other))
    git(other, "worktree", "add", "-b", record.branch, record.path, record.base_commit)
    assert cleanup_subagent_worktree("foreign")["reason"] == "ownership_mismatch"
    assert moved.is_dir() and Path(record.path).is_dir()
    assert get_subagent_worktree("foreign") is not None
