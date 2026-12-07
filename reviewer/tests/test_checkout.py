from __future__ import annotations

import asyncio
import base64
import os
import stat
import subprocess
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID, uuid4

import pytest
from app.checkout import (
    CheckoutAuthError,
    CheckoutDirtyError,
    CheckoutError,
    CheckoutManager,
    CheckoutShaNotFoundError,
    RunPaths,
    classify_git_failure,
    github_remote_url,
)
from app.config import Settings, load_settings

from tests.git_fixtures import BareRepo, _git, create_bare_repo
from tests.webhook_fixtures import REPO_FULL_NAME

T = TypeVar("T")
TOKEN = "test-only-checkout-token-1234567890"


def _settings(root: Path, *, pat: str = TOKEN, **overrides: str) -> Settings:
    env = {
        "RUN_ROOT": str(root / "runs"),
        "GITHUB_PAT": pat,
        "ALLOWLIST_REPOS": REPO_FULL_NAME,
        **overrides,
    }
    return load_settings(env)


def _manager(root: Path, bare: BareRepo, *, pat: str = TOKEN) -> CheckoutManager:
    settings = _settings(root, pat=pat)
    return CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)


def _run[T](coroutine: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coroutine)


def _task_payload(run_id: UUID) -> dict[str, object]:
    # Exactly the spec §5.8 task.json fields; ``review_language`` is the value
    # C resolves from ``auto`` (D-130), never the raw setting.
    return {
        "run_id": str(run_id),
        "repo": REPO_FULL_NAME,
        "pr_number": 42,
        "head_sha": "a" * 40,
        "review_language": "en",
        "caps": {
            "findings": 40,
            "inline_findings": 25,
            "summary_chars": 8000,
            "finding_message_chars": 4000,
            "finding_title_chars": 200,
        },
        "event": "COMMENT",
        "dry_run": False,
    }


def _pr_payload() -> dict[str, object]:
    # Exactly the spec §5.8 pr.json subset.
    return {
        "title": "Add checkout",
        "body": "Please review.",
        "author": "borissmorodin",
        "base": {"ref": "main"},
        "head": {"ref": "feature"},
        "additions": 1,
        "deletions": 1,
        "changed_files": 2,
    }


def _all_bytes(root: Path) -> bytes:
    chunks: list[bytes] = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


def test_checkout_exact_head_sha_and_clean_status(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()

    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )

    assert _run(manager.rev_parse_head(run_id)) == bare.head_sha
    assert _run(manager.status_porcelain(run_id)) == ""
    assert (paths.repo_dir / "src" / "app.py").read_text(encoding="utf-8") == "value = 2\n"
    assert (paths.repo_dir / "src" / "new_module.py").exists()
    assert _git("remote", cwd=paths.repo_dir) == ""
    assert (paths.repo_dir / ".git").is_dir()
    assert _git("rev-parse", "HEAD", cwd=paths.repo_dir) == bare.head_sha


def test_checkout_does_not_persist_pat(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()

    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )

    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    run_bytes = _all_bytes(paths.run_dir)
    assert TOKEN.encode() not in run_bytes
    assert encoded.encode() not in run_bytes
    assert b"extraheader" not in run_bytes
    assert b"AUTHORIZATION" not in run_bytes

    git_config = (paths.repo_dir / ".git" / "config").read_text(encoding="utf-8")
    assert TOKEN not in git_config
    assert "extraheader" not in git_config.lower()
    assert "authorization" not in git_config.lower()
    # safe.directory also stays in the environment, never in a config file.
    assert "safe.directory" not in git_config.lower()
    assert _git("config", "--local", "--list", cwd=paths.repo_dir).find(TOKEN) == -1


def test_input_files_contract_and_read_only(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    diff = b"diff --git a/src/app.py b/src/app.py\n"
    comments = [
        {
            "id": 1,
            "author": "reviewer",
            "body": "Please add a test.",
            "path": "src/app.py",
            "line": 1,
            "side": "RIGHT",
            "created_at": None,
            "in_reply_to_id": None,
        }
    ]
    _run(
        manager.write_inputs(
            run_id,
            task=_task_payload(run_id),
            pr=_pr_payload(),
            diff=diff,
            comments=comments,
        )
    )
    _run(manager.lock_down(run_id))

    paths = manager.paths(run_id)
    assert (paths.input_dir / "task.json").is_file()
    assert (paths.input_dir / "pr.json").is_file()
    assert (paths.input_dir / "diff.patch").read_bytes() == diff
    assert (paths.input_dir / "comments.json").is_file()
    assert TOKEN.encode() not in _all_bytes(paths.input_dir)

    for name in ("task.json", "pr.json", "diff.patch", "comments.json"):
        mode = (paths.input_dir / name).stat().st_mode
        assert mode & 0o222 == 0, name
    assert paths.repo_dir.stat().st_mode & 0o222 == 0
    assert (paths.repo_dir / "src" / "app.py").stat().st_mode & 0o222 == 0

    # status must still work on a read-only checkout
    assert _run(manager.status_porcelain(run_id)) == ""

    _run(manager.cleanup(run_id))
    assert not paths.run_dir.exists()


def test_write_inputs_rejects_secret_fields(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    paths = manager.paths(run_id)
    paths.input_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="forbidden secret field"):
        _run(
            manager.write_inputs(
                run_id,
                task={"run_id": "x", "github_pat": TOKEN},
                pr={},
                diff=b"",
                comments=[],
            )
        )


def test_lock_down_does_not_follow_symlink_targets(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("do not touch\n", encoding="utf-8")
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (paths.repo_dir / "evil-file-link").symlink_to(outside_file)
    (paths.repo_dir / "evil-dir-link").symlink_to(outside_dir)

    _run(manager.lock_down(run_id))

    assert outside_file.stat().st_mode & 0o200
    assert outside_dir.stat().st_mode & 0o200
    assert (paths.repo_dir / "evil-file-link").is_symlink()
    assert (paths.repo_dir / "evil-dir-link").is_symlink()


def test_paths_keeps_uuid_symlink_and_cleanup_unlinks_only_the_link(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_root = manager.run_root
    run_root.mkdir(parents=True)
    target = tmp_path / "symlink-target"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n", encoding="utf-8")
    run_id = uuid4()
    link = run_root / str(run_id)
    link.symlink_to(target, target_is_directory=True)

    paths = manager.paths(run_id)
    assert paths.run_dir == link
    assert paths.run_dir.is_symlink()

    with pytest.raises(CheckoutError, match="run_dir_symlink"):
        _run(
            manager.prepare(
                run_id=run_id,
                repo_full_name=REPO_FULL_NAME,
                head_sha=bare.head_sha,
            )
        )

    _run(manager.cleanup(run_id))

    assert not link.exists()
    assert target.is_dir()
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep\n"


def test_local_diff_uses_exact_base_and_head(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )

    diff = _run(
        manager.local_diff(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            base_sha=bare.base_sha,
            head_sha=bare.head_sha,
        )
    )
    expected = _git(
        "diff",
        "--no-color",
        "--no-ext-diff",
        bare.base_sha,
        bare.head_sha,
        cwd=bare.work_dir,
    ).encode()
    assert diff.decode().strip() == expected.decode()
    assert b"new_module.py" in diff


def test_missing_sha_is_superseded_error(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    missing = "0123456789abcdef0123456789abcdef01234567"

    with pytest.raises(CheckoutShaNotFoundError):
        _run(
            manager.prepare(
                run_id=run_id,
                repo_full_name=REPO_FULL_NAME,
                head_sha=missing,
            )
        )
    assert (manager.paths(run_id).repo_dir / ".git" / "config").exists()
    config = (manager.paths(run_id).repo_dir / ".git" / "config").read_text(encoding="utf-8")
    assert TOKEN not in config


def test_status_porcelain_detects_modification(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    (paths.repo_dir / "untracked.txt").write_text("changed\n", encoding="utf-8")

    status = _run(manager.status_porcelain(run_id))
    assert "untracked.txt" in status


def test_cleanup_is_idempotent_and_preserves_foreign_dirs(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    run_root = manager.run_root
    foreign = run_root / "not-a-run-directory"
    foreign.mkdir()

    _run(manager.cleanup(run_id))
    _run(manager.cleanup(run_id))

    assert not manager.paths(run_id).run_dir.exists()
    assert foreign.is_dir()


def test_cleanup_stale_only_removes_old_uuid_dirs(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_root = manager.run_root
    run_root.mkdir(parents=True)

    old_removed = uuid4()
    old_active = uuid4()
    fresh = uuid4()
    for run_id in (old_removed, old_active, fresh):
        target = run_root / str(run_id)
        target.mkdir()
        (target / "repo").mkdir()

    two_days_ago = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    for run_id in (old_removed, old_active):
        os.utime(run_root / str(run_id), (two_days_ago, two_days_ago))
    foreign = run_root / "keep-me"
    foreign.mkdir()

    removed = _run(manager.cleanup_stale(active_run_ids=frozenset({old_active})))

    assert removed == [old_removed]
    assert not (run_root / str(old_removed)).exists()
    assert (run_root / str(old_active)).is_dir()
    assert (run_root / str(fresh)).is_dir()
    assert foreign.is_dir()


def test_cleanup_stale_unlinks_old_symlink_without_target(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_root = manager.run_root
    run_root.mkdir(parents=True)
    target = tmp_path / "stale-symlink-target"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n", encoding="utf-8")
    run_id = uuid4()
    link = run_root / str(run_id)
    link.symlink_to(target, target_is_directory=True)
    old = (datetime.now(UTC) - timedelta(days=2)).timestamp()
    os.utime(link, (old, old), follow_symlinks=False)

    removed = _run(manager.cleanup_stale(active_run_ids=frozenset()))

    assert removed == [run_id]
    assert not link.exists()
    assert target.is_dir()
    assert (target / "keep.txt").is_file()


def test_free_bytes_is_available(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)

    free = manager.free_bytes()

    assert free is None or free > 0


def test_paths_rejects_invalid_run_id(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)

    with pytest.raises(ValueError, match="run_id must be a UUID"):
        manager.paths("../../etc")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("stderr", "has_token", "expected"),
    [
        ("fatal: could not read Username for 'https://github.com'", True, CheckoutAuthError),
        ("fatal: Authentication failed for 'https://github.com/o/r'", True, CheckoutAuthError),
        ("fatal: couldn't find remote ref deadbeef", True, CheckoutShaNotFoundError),
        ("fatal: remote error: upload-pack: not our ref deadbeef", True, CheckoutShaNotFoundError),
        ("fatal: repository not found", True, CheckoutAuthError),
        ("fatal: repository not found", False, None),
        ("fatal: some other failure", True, None),
    ],
)
def test_classify_git_failure(
    stderr: str,
    has_token: bool,
    expected: type[BaseException] | None,
) -> None:
    error = classify_git_failure(stderr, has_token=has_token)

    if expected is None:
        assert type(error) is not CheckoutAuthError
        assert type(error) is not CheckoutShaNotFoundError
    else:
        assert isinstance(error, expected)


def test_github_remote_url_has_no_credentials() -> None:
    assert github_remote_url("BorisSmorodin/Yandex-Takehome") == (
        "https://github.com/borissmorodin/yandex-takehome.git"
    )
    with pytest.raises(CheckoutError):
        github_remote_url("not a repo")


def test_dirty_error_type_is_stable() -> None:
    assert CheckoutDirtyError.code == "checkout_modified"
    assert CheckoutAuthError.code == "auth_failed"


def _config_entries(env: dict[str, str]) -> list[tuple[str, str]]:
    count = int(env["GIT_CONFIG_COUNT"])
    return [
        (env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"]) for index in range(count)
    ]


def test_git_env_declares_safe_directory_without_pat(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare, pat="")
    paths = manager.paths(uuid4())

    env = manager._git_env(paths)
    entries = _config_entries(env)

    assert env["GIT_CONFIG_COUNT"] == "1"
    assert entries == [("safe.directory", str(paths.repo_dir))]
    assert paths.repo_dir.is_absolute()
    assert str(paths.repo_dir) != str(manager.run_root)
    assert "*" not in entries[0][1]
    assert "GIT_CONFIG_KEY_1" not in env
    assert "GIT_CONFIG_VALUE_1" not in env


def test_git_env_keeps_pat_header_and_safe_directory(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    paths = manager.paths(uuid4())
    encoded = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()

    env = manager._git_env(paths)
    entries = _config_entries(env)

    assert env["GIT_CONFIG_COUNT"] == "2"
    assert entries == [
        ("safe.directory", str(paths.repo_dir)),
        ("http.extraheader", f"AUTHORIZATION: basic {encoded}"),
    ]
    assert all(value != "*" for _, value in entries)
    assert "GIT_CONFIG_KEY_2" not in env


def test_git_env_safe_directory_is_exact_run_repo_not_run_root(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    first = manager.paths(uuid4())
    second = manager.paths(uuid4())

    first_value = dict(_config_entries(manager._git_env(first)))["safe.directory"]
    second_value = dict(_config_entries(manager._git_env(second)))["safe.directory"]

    assert first_value == str(first.repo_dir) == str(first.run_dir / "repo")
    assert second_value == str(second.repo_dir) == str(second.run_dir / "repo")
    assert first_value != second_value
    # Not RUN_ROOT and not an ancestor of this run's checkout.
    assert first_value != str(manager.run_root)
    assert Path(first_value).parent == first.run_dir
    assert Path(first_value).is_absolute()


class _ForeignOwnerCheckoutManager(CheckoutManager):
    """Test double: git's own ownership hook, production config entries kept."""

    def _git_env(self, paths: RunPaths) -> dict[str, str]:
        env = super()._git_env(paths)
        # git treats the repository as owned by another uid and refuses to run
        # unless the exact repository path is listed in safe.directory. This
        # reproduces "dubious ownership" without root and without chown.
        env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
        return env


def _git_supports_foreign_owner_hook(probe: Path) -> bool:
    probe.mkdir()
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
    }
    subprocess.run(["git", "init", "--quiet"], cwd=probe, check=True, capture_output=True, env=env)
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=probe,
        check=False,
        capture_output=True,
        env=env,
    )
    return b"dubious ownership" in result.stderr


def _env_without_safe_directory(env: dict[str, str]) -> dict[str, str]:
    entries = [entry for entry in _config_entries(env) if entry[0] != "safe.directory"]
    rebuilt = {key: value for key, value in env.items() if not key.startswith("GIT_CONFIG_")}
    rebuilt["GIT_CONFIG_COUNT"] = str(len(entries))
    for index, (key, value) in enumerate(entries):
        rebuilt[f"GIT_CONFIG_KEY_{index}"] = key
        rebuilt[f"GIT_CONFIG_VALUE_{index}"] = value
    return rebuilt


def test_status_and_rev_parse_survive_foreign_repo_owner(tmp_path: Path) -> None:
    if not _git_supports_foreign_owner_hook(tmp_path / "owner-probe"):
        pytest.skip("this git build ignores GIT_TEST_ASSUME_DIFFERENT_OWNER")
    bare = create_bare_repo(tmp_path)
    run_id = uuid4()
    settings = _settings(tmp_path)
    owner = CheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)
    paths = _run(
        owner.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    # lock_down is what changes the reported owner of repo_dir on a bind mount.
    _run(owner.lock_down(run_id))
    assert os.stat(paths.repo_dir).st_uid == os.geteuid()
    manager = _ForeignOwnerCheckoutManager(settings, remote_url_factory=lambda repo: bare.uri)

    # Control: the same foreign-owner situation fails without the entry.
    without_entry = subprocess.run(
        ["git", "status", "--porcelain=v1"],
        cwd=paths.repo_dir,
        check=False,
        capture_output=True,
        env=_env_without_safe_directory(manager._git_env(paths)),
    )
    assert without_entry.returncode != 0
    assert b"dubious ownership" in without_entry.stderr

    # With _git_env the same commands succeed and behave as before.
    assert _run(manager.status_porcelain(run_id)) == ""
    assert _run(manager.rev_parse_head(run_id)) == bare.head_sha


def test_read_only_bits_are_removed_for_every_file(tmp_path: Path) -> None:
    bare = create_bare_repo(tmp_path)
    manager = _manager(tmp_path, bare)
    run_id = uuid4()
    paths = _run(
        manager.prepare(
            run_id=run_id,
            repo_full_name=REPO_FULL_NAME,
            head_sha=bare.head_sha,
        )
    )
    _run(manager.lock_down(run_id))

    for path in paths.repo_dir.rglob("*"):
        if path.is_symlink():
            continue
        mode = path.stat().st_mode
        assert mode & stat.S_IWUSR == 0, path
        assert mode & stat.S_IWGRP == 0, path
        assert mode & stat.S_IWOTH == 0, path
