"""Explicit local Git worktree isolation for delegated coding work.

This is runtime infrastructure, not a model-facing tool. Never silently downgrade
requested isolation, copy uncommitted parent files, or remove useful child work.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from core.spark_constants import get_spark_home
from core.utils import atomic_json_write

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\Z")
_COMMIT = re.compile(r"[a-fA-F0-9]{4,64}\Z")
_GIT_TIMEOUT = 30


class WorktreeIsolationError(RuntimeError):
    """Requested isolation could not be established; no shared-directory fallback."""


@dataclass(frozen=True)
class SubagentWorktree:
    run_id: str
    repository: str
    base_commit: str
    branch: str
    path: str
    active: bool = True
    setup_status: str = "not_requested"
    setup_error: str | None = None
    # Legacy records were first published only after a successful Git add.
    creation_status: str = "ready"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _identity(run_id: str) -> str:
    if not isinstance(run_id, str) or not _ID.fullmatch(run_id):
        raise WorktreeIsolationError("Worktree run ID must contain only letters, digits, '-' and '_'")
    return run_id


def _root() -> Path:
    return get_spark_home().resolve() / "subagent-worktrees"


def _metadata_path(run_id: str) -> Path:
    return _root() / f"{_identity(run_id)}.json"


def _git(directory: str | Path, *args: str) -> str:
    # Git's process cwd and arguments are explicit; never change process-global
    # cwd/environment while other agents are running.
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
            cwd=directory, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=_GIT_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeIsolationError(f"Git worktree inspection failed: {exc}") from exc
    if result.returncode:
        raise WorktreeIsolationError(result.stderr.strip()[:2000] or "Git worktree command failed")
    return result.stdout.strip()


def _save(record: SubagentWorktree) -> None:
    atomic_json_write(_metadata_path(record.run_id), record.as_dict())


def _persist(record: SubagentWorktree) -> None:
    try:
        _save(record)
    except OSError as exc:
        detail = (
            "Git add not started" if record.creation_status == "creating" else "Worktree retained"
        )
        raise WorktreeIsolationError(
            f"{detail} at {record.path}; metadata save failed: {exc}"
        ) from exc


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    if path.is_symlink():
        raise WorktreeIsolationError("Unexpected worktree lock symlink")
    with path.open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
        else:
            import fcntl

        deadline = time.monotonic() + _GIT_TIMEOUT
        while True:
            try:
                if sys.platform == "win32":
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise WorktreeIsolationError("Timed out waiting for worktree lock") from exc
                time.sleep(0.01)
        try:
            yield
        finally:
            if sys.platform == "win32":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _repository_lock(repository: str):
    # Git reads other checkout registrations during add/remove. Serialize across
    # profiles and linked roots, including the checks just before removal.
    common = Path(_git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return _file_lock(common / "spark-subagent-worktree.lock")


def _run_lock(run_id: str):
    # A profile can receive the same run ID from two different repositories.
    target = _metadata_path(run_id)
    if target.parent.is_symlink():
        raise WorktreeIsolationError("Unexpected worktree storage symlink")
    target.parent.mkdir(parents=True, exist_ok=True)
    return _file_lock(target.with_suffix(".lock"))


def get_subagent_worktree(run_id: str) -> SubagentWorktree | None:
    try:
        target = _metadata_path(run_id)
        if target.is_symlink():
            raise WorktreeIsolationError("Worktree metadata is a symlink; retain for inspection")
        value = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise WorktreeIsolationError(f"Cannot read worktree metadata: {exc}") from exc
    try:
        record = SubagentWorktree(**value)
    except (TypeError, ValueError) as exc:
        raise WorktreeIsolationError("Invalid worktree metadata; retain for inspection") from exc
    if not isinstance(record.active, bool) or not all(
        isinstance(field, str)
        for field in (record.repository, record.path, record.branch, record.base_commit)
    ):
        raise WorktreeIsolationError("Invalid worktree metadata; retain for inspection")
    if record.run_id != run_id:
        raise WorktreeIsolationError("Worktree ownership mismatch")
    return record


def _run_setup(command: list[str], directory: Path, timeout: int) -> None:
    # Keep verbose setup output off the Python heap, and terminate the process
    # group on timeout before recording that setup no longer owns the checkout.
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(
            command, cwd=directory, stdin=subprocess.DEVNULL, stdout=output,
            stderr=subprocess.STDOUT, start_new_session=os.name != "nt",
        )
        try:
            status = process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        if status:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            output.seek(0, os.SEEK_END)
            output.seek(max(0, output.tell() - 2000))
            detail = output.read().decode("utf-8", errors="replace")
            raise WorktreeIsolationError(f"Setup exited {status}: {detail}")


def create_subagent_worktree(
    parent_cwd: str | Path,
    run_id: str,
    *,
    backend: str = "local",
    base_commit: str | None = None,
    setup_commands: list[list[str]] | None = None,
    setup_timeout: int = 120,
) -> SubagentWorktree:
    """Create a checkout at committed content; setup commands are trusted config.

    Failures retain the worktree and metadata for diagnosis. Setup receives argv
    lists, not shell fragments. This function never merges or edits parent files.
    """
    _identity(run_id)
    if backend != "local":
        raise WorktreeIsolationError(f"Worktree isolation is unsupported for backend {backend!r}")
    try:
        directory = Path(parent_cwd).expanduser().resolve(strict=True)
    except OSError as exc:
        raise WorktreeIsolationError(f"Parent directory is unavailable: {exc}") from exc
    repository = _git(directory, "rev-parse", "--show-toplevel")
    if base_commit is not None and not _COMMIT.fullmatch(base_commit):
        raise WorktreeIsolationError("Base commit must be a hexadecimal commit ID")
    commit = _git(repository, "rev-parse", "--verify", f"{base_commit or 'HEAD'}^{{commit}}")
    branch = f"feat/subagent-{run_id}"
    checkout = _root() / "checkouts" / run_id
    metadata = _metadata_path(run_id)
    if setup_commands is not None and (
        not isinstance(setup_commands, list)
        or any(
            not isinstance(command, list)
            or not command
            or any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command)
            for command in setup_commands
        )
    ):
        raise WorktreeIsolationError("Setup commands must be non-empty argv lists")
    record = SubagentWorktree(
        run_id, repository, commit, branch, str(checkout), creation_status="creating"
    )
    with _run_lock(run_id):
        if os.path.lexists(metadata) or os.path.lexists(checkout):
            raise WorktreeIsolationError(
                "Worktree run already exists; inspect it instead of overwriting"
            )
        checkout.parent.mkdir(parents=True, exist_ok=True)
        if checkout.parent.is_symlink():
            raise WorktreeIsolationError("Unexpected worktree storage symlink")
        # Reserve before Git can leave any side effects. Only this creator can
        # advance an incomplete record. A restart must never replay Git or setup.
        _persist(record)
    try:
        with _repository_lock(repository):
            _git(repository, "worktree", "add", "-b", branch, str(checkout), commit)
    except (OSError, WorktreeIsolationError) as exc:
        _persist(replace(record, creation_status="failed"))
        raise WorktreeIsolationError(f"Worktree add failed at {checkout}: {exc}") from exc
    record = replace(
        record,
        creation_status="ready",
        setup_status="running" if setup_commands else "not_requested",
    )
    _persist(record)
    if not setup_commands:
        return record
    for command in setup_commands:
        try:
            _run_setup(command, checkout, max(1, min(setup_timeout, 600)))
        except (OSError, subprocess.TimeoutExpired, WorktreeIsolationError) as exc:
            failed = replace(
                record, active=False, setup_status="failed", setup_error=str(exc)[:2000]
            )
            _persist(failed)
            raise WorktreeIsolationError(
                f"Setup failed; worktree retained at {checkout}: {exc}"
            ) from exc
    record = replace(record, setup_status="completed")
    _persist(record)
    return record


def _incomplete(record: SubagentWorktree) -> bool:
    return record.creation_status != "ready" or record.setup_status not in (
        "not_requested",
        "completed",
        "failed",
    )


def finish_subagent_worktree(run_id: str) -> SubagentWorktree:
    """Mark terminal ownership only after the child and its tools have stopped."""
    with _run_lock(run_id):
        record = get_subagent_worktree(run_id)
        if record is None:
            raise WorktreeIsolationError("Worktree metadata not found")
        if _incomplete(record):
            raise WorktreeIsolationError("Worktree creation incomplete; retain for inspection")
        record = replace(record, active=False)
        _persist(record)
        return record


def _inspection_reason(record: SubagentWorktree) -> str | None:
    """Read Git's registration and checkout independently, without refreshing the index."""
    checkout = _root() / "checkouts" / record.run_id
    if (
        Path(record.path) != checkout
        or checkout.resolve() != checkout
        or record.branch != f"feat/subagent-{record.run_id}"
        or not Path(record.repository).is_absolute()
    ):
        return "ownership_mismatch"
    if not checkout.is_dir():
        return "missing"
    entries = _git(record.repository, "worktree", "list", "--porcelain", "-z").split("\0\0")
    entry = next(
        (e.split("\0") for e in entries if e.startswith(f"worktree {checkout.as_posix()}\0")), None
    )
    if not entry or not (checkout / ".git").is_file() or (checkout / ".git").is_symlink():
        return "ownership_mismatch"
    if f"branch refs/heads/{record.branch}" not in entry:
        return "branch_changed"
    for root in (record.repository, record.path):
        if Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != Path(root):
            return "ownership_mismatch"
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if Path(_git(checkout, *common)).resolve() != Path(_git(record.repository, *common)).resolve():
        return "ownership_mismatch"
    if _git(checkout, "symbolic-ref", "HEAD") != f"refs/heads/{record.branch}":
        return "branch_changed"
    if (
        f"HEAD {record.base_commit}" not in entry
        or _git(checkout, "rev-parse", "HEAD") != record.base_commit
    ):
        return "committed"
    if _git(
        checkout,
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignored",
    ):
        return "dirty"
    return None


def list_retained_worktrees() -> list[dict[str, Any]]:
    """Read-only recovery report for incomplete creation, failed setup and orphan paths.

    A matching Git registration does not prove the creator stopped or setup finished.
    Never adopt a checkout, advance metadata, or repeat setup during discovery.
    """
    root = _root()
    ids = {p.stem for p in root.glob("*.json")} | {p.name for p in (root / "checkouts").glob("*")}
    results: list[dict[str, Any]] = []
    for run_id in sorted(ids):
        if not _ID.fullmatch(run_id):
            continue
        try:
            record = get_subagent_worktree(run_id)
            if record is None:
                results.append(
                    {
                        "run_id": run_id,
                        "path": str(root / "checkouts" / run_id),
                        "reason": "unowned",
                    }
                )
                continue
            if not _incomplete(record) and record.setup_status != "failed":
                continue
            reason = _inspection_reason(record)
            if reason is None:
                reason = "setup_failed" if record.setup_status == "failed" else "incomplete"
            results.append({"worktree": record.as_dict(), "reason": reason})
        except (WorktreeIsolationError, OSError, ValueError) as exc:
            results.append({"run_id": run_id, "reason": "inspection_failed", "error": str(exc)})
    return results


def cleanup_subagent_worktree(run_id: str) -> dict[str, Any]:
    """Remove only an inactive, unchanged checkout. Never force removal or delete its branch."""
    with _run_lock(run_id):
        record = get_subagent_worktree(run_id)
        if record is None:
            unowned = os.path.lexists(_root() / "checkouts" / run_id)
            return {"removed": False, "reason": "unowned" if unowned else "not_found"}
        if _incomplete(record):
            return {"removed": False, "reason": "incomplete", "worktree": record.as_dict()}
        if record.active:
            return {"removed": False, "reason": "active", "worktree": record.as_dict()}
        try:
            with _repository_lock(record.repository):
                reason = _inspection_reason(record)
                if reason:
                    return {"removed": False, "reason": reason, "worktree": record.as_dict()}
                _git(record.repository, "worktree", "remove", record.path)
        except (WorktreeIsolationError, OSError, ValueError) as exc:
            return {"removed": False, "reason": "inspection_failed", "error": str(exc)}
        _metadata_path(run_id).unlink()
        return {"removed": True, "branch": record.branch, "base_commit": record.base_commit}
