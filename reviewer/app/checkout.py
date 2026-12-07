"""Per-run checkout and read-only input preparation (spec §9, §5.8).

The manager is the only component besides the GitHub client that touches git
credentials. It keeps every run in its own directory under ``RUN_ROOT``:

``RUN_ROOT/<run_id>/repo``
    shallow checkout of the exact head SHA, no remote left behind;
``RUN_ROOT/<run_id>/input``
    ``task.json``, ``pr.json``, ``diff.patch`` and ``comments.json`` for B;
``RUN_ROOT/<run_id>/tmp`` and ``home``
    disposable HOME/XDG cache used by git and removed on cleanup.

The PAT is passed to git as a temporary ``http.extraheader`` via the
``GIT_CONFIG_COUNT`` environment mechanism. It is never written to
``.git/config``, the remote URL, command-line arguments or logs. The remote URL
itself contains no credentials and is removed after the fetch.

The same mechanism also declares ``safe.directory`` for exactly this run's
``repo`` directory. After ``lock_down`` chmod on a bind mount the repository
directory may report a different owner, and git then refuses to run
("dubious ownership"). The worker owns everything under ``RUN_ROOT`` and created
the repository itself, so trusting that single absolute path is the narrowest
fix: no ``*`` entry and no global/filled-in ``.git/config``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import signal
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID

from app.config import Settings

logger = logging.getLogger(__name__)

_GITHUB_REMOTE_TEMPLATE: Final[str] = "https://github.com/{repo}.git"
_REPO_FULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_ERROR_CHARS: Final[int] = 500
STALE_RUN_DIR_AGE: Final[timedelta] = timedelta(hours=24)

# Keys that must never appear in an input payload delivered to B (spec §5.8).
_FORBIDDEN_INPUT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "access_token",
        "provider_api_key",
        "api_key",
        "database_url",
        "github_pat",
        "password",
        "pat",
        "secret",
        "token",
        "webhook_secret",
    }
)

_AUTH_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "authentication failed",
    "could not read username",
    "could not read password",
    "terminal prompts disabled",
    "invalid username or password",
    "http 401",
    "http 403",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
)
_SHA_NOT_FOUND_MARKERS: Final[tuple[str, ...]] = (
    "couldn't find remote ref",
    "remote error: upload-pack: not our ref",
    "not our ref",
    "unadvertised object",
)
_REPOSITORY_NOT_FOUND_MARKER: Final[str] = "repository not found"


class CheckoutError(Exception):
    """A sanitized checkout failure with a stable machine-readable code."""

    code: str = "checkout_failed"

    def __init__(self, code: str | None = None, message: str = "") -> None:
        if code is not None:
            self.code = code
        self.message = sanitize_message(message)
        super().__init__(self.code)


class CheckoutAuthError(CheckoutError):
    code = "auth_failed"


class CheckoutShaNotFoundError(CheckoutError):
    code = "head_sha_not_found"


class CheckoutSupersededError(CheckoutError):
    code = "head_sha_mismatch"


class CheckoutTimeoutError(CheckoutError):
    code = "checkout_timeout"


class CheckoutDirtyError(CheckoutError):
    code = "checkout_modified"


def sanitize_message(message: str, *, secrets: Sequence[str] = ()) -> str:
    """Strip credentials and bound a git/GitHub error before it is logged."""
    sanitized = message
    for secret in secrets:
        if secret:
            sanitized = sanitized.replace(secret, "***")
    # URLs such as https://user:token@host/... must not survive in logs.
    sanitized = re.sub(r"(?i)(://)[^/@\s]+@", r"\1***@", sanitized)
    sanitized = " ".join(sanitized.split())
    return sanitized[:_MAX_ERROR_CHARS]


def classify_git_failure(stderr: str, *, has_token: bool) -> CheckoutError:
    """Map a git stderr line to a typed checkout error.

    ``has_token`` distinguishes a deleted/inaccessible repository from a
    credential problem when GitHub returns the same "repository not found"
    message for both.
    """
    lowered = stderr.lower()
    if any(marker in lowered for marker in _SHA_NOT_FOUND_MARKERS):
        return CheckoutShaNotFoundError(message=stderr)
    if any(marker in lowered for marker in _AUTH_ERROR_MARKERS):
        return CheckoutAuthError(message=stderr)
    if _REPOSITORY_NOT_FOUND_MARKER in lowered and has_token:
        return CheckoutAuthError(message=stderr)
    return CheckoutError(message=stderr)


def github_remote_url(repo_full_name: str) -> str:
    """Build the credential-free remote URL for a repository."""
    normalized = repo_full_name.strip().lower()
    if _REPO_FULL_NAME_RE.fullmatch(normalized) is None:
        raise CheckoutError("invalid_repo_name")
    owner, name = normalized.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise CheckoutError("invalid_repo_name")
    return _GITHUB_REMOTE_TEMPLATE.format(repo=normalized)


@dataclass(frozen=True)
class RunPaths:
    """Absolute directories owned by exactly one run."""

    run_dir: Path
    repo_dir: Path
    input_dir: Path
    tmp_dir: Path
    home_dir: Path


class CheckoutService(Protocol):
    """Checkout/preparation operations used by the worker and sweeper."""

    def paths(self, run_id: UUID) -> RunPaths: ...

    def free_bytes(self) -> int | None: ...

    async def prepare(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        head_sha: str,
    ) -> RunPaths: ...

    async def write_inputs(
        self,
        run_id: UUID,
        *,
        task: Mapping[str, object],
        pr: Mapping[str, object],
        diff: bytes,
        comments: Sequence[Mapping[str, object]],
    ) -> None: ...

    async def lock_down(self, run_id: UUID) -> None: ...

    async def status_porcelain(self, run_id: UUID) -> str: ...

    async def local_diff(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        base_sha: str,
        head_sha: str,
    ) -> bytes: ...

    async def cleanup(self, run_id: UUID) -> None: ...

    async def cleanup_stale(
        self,
        *,
        active_run_ids: frozenset[UUID],
        older_than: timedelta = STALE_RUN_DIR_AGE,
    ) -> list[UUID]: ...


class CheckoutManager:
    """Owns the per-run filesystem, git checkout and B input files."""

    def __init__(
        self,
        settings: Settings,
        *,
        git_binary: str = "git",
        remote_url_factory: Callable[[str], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._git_binary = git_binary
        self._remote_url_factory = (
            remote_url_factory if remote_url_factory is not None else github_remote_url
        )
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))
        self._run_root = settings.run_root.expanduser().resolve()

    @property
    def run_root(self) -> Path:
        return self._run_root

    def paths(self, run_id: UUID) -> RunPaths:
        if not isinstance(run_id, UUID):
            raise ValueError("run_id must be a UUID")
        # Keep the direct child path: resolving a UUID symlink here would make
        # cleanup operate on the symlink target. Symlink safety is enforced by
        # prepare/cleanup explicitly.
        run_dir = self._run_root / str(run_id)
        if run_dir.parent != self._run_root or run_dir.name != str(run_id):
            raise ValueError("run directory escapes RUN_ROOT")
        return RunPaths(
            run_dir=run_dir,
            repo_dir=run_dir / "repo",
            input_dir=run_dir / "input",
            tmp_dir=run_dir / "tmp",
            home_dir=run_dir / "home",
        )

    def free_bytes(self) -> int | None:
        path = self._run_root
        while not path.exists() and path != path.parent:
            path = path.parent
        try:
            return shutil.disk_usage(path).free
        except OSError:
            return None

    async def prepare(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        head_sha: str,
    ) -> RunPaths:
        """Create a fresh shallow checkout at exactly ``head_sha``."""
        normalized_sha = head_sha.strip().lower()
        if _SHA_RE.fullmatch(normalized_sha) is None:
            raise CheckoutError("invalid_head_sha")
        try:
            remote_url = self._remote_url_factory(repo_full_name)
        except CheckoutError:
            raise
        except Exception as exc:  # pragma: no cover - defensive contract guard
            raise CheckoutError("invalid_repo_name", str(exc)) from exc

        paths = self.paths(run_id)
        if paths.run_dir.is_symlink():
            raise CheckoutError("run_dir_symlink", "run directory must not be a symlink")
        self._reset_run_dirs(paths)

        deadline = time.monotonic() + self._settings.checkout_timeout_seconds
        env = self._git_env(paths)
        git = self._git_binary

        await self._run_git(
            (git, "init", "--quiet"),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        await self._run_git(
            (git, "config", "core.hooksPath", os.devnull),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        await self._run_git(
            (git, "remote", "add", "origin", remote_url),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        try:
            await self._run_git(
                (
                    git,
                    "fetch",
                    "--quiet",
                    "--depth=1",
                    "--no-tags",
                    "origin",
                    normalized_sha,
                ),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
            )
            await self._run_git(
                (git, "checkout", "--quiet", "--detach", "FETCH_HEAD"),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
            )
        finally:
            # The remote URL is credential-free, but removing it keeps the
            # checkout free of a live origin and matches spec §9.1.
            await self._run_git(
                (git, "remote", "remove", "origin"),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
                check=False,
            )

        actual = await self.rev_parse_head(run_id)
        if actual != normalized_sha:
            raise CheckoutSupersededError(
                "head_sha_mismatch",
                "checkout HEAD does not match the job",
            )
        await self._assert_clean(paths, env=env, deadline=deadline)
        return paths

    async def write_inputs(
        self,
        run_id: UUID,
        *,
        task: Mapping[str, object],
        pr: Mapping[str, object],
        diff: bytes,
        comments: Sequence[Mapping[str, object]],
    ) -> None:
        """Write the spec §5.8 input contract with no secrets."""
        _assert_no_secret_fields(task)
        _assert_no_secret_fields(pr)
        for comment in comments:
            _assert_no_secret_fields(comment)

        paths = self.paths(run_id)
        paths.input_dir.mkdir(parents=True, exist_ok=True)
        documents = {
            "task.json": task,
            "pr.json": pr,
            "comments.json": list(comments),
        }
        for name, document in documents.items():
            target = paths.input_dir / name
            target.write_text(
                json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
            target.chmod(0o644)
        diff_path = paths.input_dir / "diff.patch"
        diff_path.write_bytes(diff)
        diff_path.chmod(0o644)

    async def lock_down(self, run_id: UUID) -> None:
        """Remove write bits from the checkout and input trees.

        B mounts both directories read-only in T-5; the permissions are a
        second, container-independent boundary. Cleanup restores write access
        before deleting the tree.
        """
        paths = self.paths(run_id)
        self._make_read_only(paths.repo_dir)
        self._make_read_only(paths.input_dir)

    async def status_porcelain(self, run_id: UUID) -> str:
        paths = self.paths(run_id)
        env = self._git_env(paths)
        deadline = time.monotonic() + self._settings.checkout_timeout_seconds
        output = await self._run_git(
            (
                self._git_binary,
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain=v1",
                "-z",
            ),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        return output.replace("\x00", "\n").strip()

    async def rev_parse_head(self, run_id: UUID) -> str:
        paths = self.paths(run_id)
        env = self._git_env(paths)
        deadline = time.monotonic() + self._settings.checkout_timeout_seconds
        output = await self._run_git(
            (self._git_binary, "rev-parse", "HEAD"),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        return output.strip().lower()

    async def local_diff(
        self,
        *,
        run_id: UUID,
        repo_full_name: str,
        base_sha: str,
        head_sha: str,
    ) -> bytes:
        """Produce a tree diff between an exact base and head SHA.

        This is the offline/dry-run alternative to the GitHub diff endpoint;
        the production worker uses ``application/vnd.github.v3.diff``.
        """
        normalized_base = base_sha.strip().lower()
        normalized_head = head_sha.strip().lower()
        if _SHA_RE.fullmatch(normalized_base) is None or _SHA_RE.fullmatch(normalized_head) is None:
            raise CheckoutError("invalid_head_sha")
        paths = self.paths(run_id)
        env = self._git_env(paths)
        deadline = time.monotonic() + self._settings.checkout_timeout_seconds
        remote_url = self._remote_url_factory(repo_full_name)
        git = self._git_binary
        await self._run_git(
            (git, "remote", "add", "origin", remote_url),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        try:
            await self._run_git(
                (git, "fetch", "--quiet", "--depth=1", "--no-tags", "origin", normalized_base),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
            )
            base_actual = await self._run_git(
                (git, "rev-parse", "FETCH_HEAD"),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
            )
            if base_actual.strip().lower() != normalized_base:
                raise CheckoutError("base_sha_mismatch")
            return (
                await self._run_git(
                    (git, "diff", "--no-color", "--no-ext-diff", normalized_base, normalized_head),
                    cwd=paths.repo_dir,
                    env=env,
                    deadline=deadline,
                    secret_values=self._secret_values(),
                )
            ).encode("utf-8")
        finally:
            await self._run_git(
                (git, "remote", "remove", "origin"),
                cwd=paths.repo_dir,
                env=env,
                deadline=deadline,
                secret_values=self._secret_values(),
                check=False,
            )

    async def cleanup(self, run_id: UUID) -> None:
        """Remove one run directory; idempotent and never touches other runs."""
        try:
            paths = self.paths(run_id)
        except ValueError:
            logger.warning("checkout_cleanup_rejected run_id=%s", run_id)
            return
        try:
            if paths.run_dir.is_symlink():
                # Remove only the link, never the target it points at.
                paths.run_dir.unlink()
            else:
                _remove_tree(paths.run_dir)
        except OSError as exc:
            logger.warning(
                "checkout_cleanup_failed run=%s error_type=%s",
                run_id,
                type(exc).__name__,
            )

    async def cleanup_stale(
        self,
        *,
        active_run_ids: frozenset[UUID],
        older_than: timedelta = STALE_RUN_DIR_AGE,
    ) -> list[UUID]:
        """Remove expired UUID-shaped run directories, never foreign entries."""
        if not self._run_root.is_dir():
            return []
        cutoff = self._clock() - older_than
        removed: list[UUID] = []
        for child in self._run_root.iterdir():
            try:
                run_id = UUID(child.name)
            except ValueError:
                # Not ours: leave foreign directories alone.
                continue
            if run_id in active_run_ids:
                continue
            try:
                modified = datetime.fromtimestamp(child.lstat().st_mtime, tz=UTC)
            except OSError:
                continue
            if modified >= cutoff:
                continue
            if child.is_symlink():
                try:
                    child.unlink()
                except OSError as exc:
                    logger.warning(
                        "checkout_stale_unlink_failed run=%s error_type=%s",
                        run_id,
                        type(exc).__name__,
                    )
                else:
                    removed.append(run_id)
                continue
            if not child.is_dir():
                continue
            try:
                _remove_tree(child)
            except OSError as exc:
                logger.warning(
                    "checkout_stale_cleanup_failed run=%s error_type=%s",
                    run_id,
                    type(exc).__name__,
                )
                continue
            removed.append(run_id)
        return removed

    async def _assert_clean(
        self, paths: RunPaths, *, env: Mapping[str, str], deadline: float
    ) -> None:
        output = await self._run_git(
            (
                self._git_binary,
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain=v1",
                "-z",
            ),
            cwd=paths.repo_dir,
            env=env,
            deadline=deadline,
            secret_values=self._secret_values(),
        )
        if output.strip():
            raise CheckoutDirtyError("checkout is not clean")

    def _reset_run_dirs(self, paths: RunPaths) -> None:
        _remove_tree(paths.run_dir)
        self._run_root.mkdir(parents=True, exist_ok=True)
        for directory in (
            paths.run_dir,
            paths.repo_dir,
            paths.input_dir,
            paths.tmp_dir,
            paths.home_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o755)

    def _secret_values(self) -> tuple[str, ...]:
        pat = self._settings.github_pat
        if pat is None:
            return ()
        token = pat.get_secret_value()
        encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        return (token, encoded)

    def _git_env(self, paths: RunPaths) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(paths.home_dir),
            "XDG_CONFIG_HOME": str(paths.tmp_dir / "config"),
            "XDG_CACHE_HOME": str(paths.tmp_dir / "cache"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "LC_ALL": "C",
            "LANG": "C",
        }
        # All git config entries travel through the GIT_CONFIG_* environment
        # mechanism: nothing is written to .git/config, the system config or a
        # user-global config.
        config_entries: list[tuple[str, str]] = [
            # `git status`/`rev-parse` refuse a repository whose owner differs
            # from the current uid ("dubious ownership", rc=128). On a Docker
            # Desktop bind mount the repository directory can report a
            # different owner after lock_down chmod, even though the worker
            # still owns the tree. Trust exactly this run's checkout — never
            # "*" and never the whole RUN_ROOT — because the worker is the
            # only writer under RUN_ROOT and created this repository itself.
            ("safe.directory", str(paths.repo_dir)),
        ]
        pat = self._settings.github_pat
        if pat is not None:
            token = pat.get_secret_value()
            encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
            # The header never reaches argv, .git/config or a credential file.
            config_entries.append(("http.extraheader", f"AUTHORIZATION: basic {encoded}"))
        env["GIT_CONFIG_COUNT"] = str(len(config_entries))
        for index, (key, value) in enumerate(config_entries):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    async def _run_git(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        env: Mapping[str, str],
        deadline: float,
        secret_values: Sequence[str],
        check: bool = True,
    ) -> str:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CheckoutTimeoutError()
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=dict(env),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(),
                timeout=remaining,
            )
        except TimeoutError as exc:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                process.kill()
            await process.wait()
            raise CheckoutTimeoutError() from exc

        stdout = stdout_bytes.decode("utf-8", errors="replace")
        stderr = stderr_bytes.decode("utf-8", errors="replace")
        if check and process.returncode != 0:
            error = classify_git_failure(
                sanitize_message(stderr, secrets=secret_values),
                has_token=self._settings.github_pat is not None,
            )
            logger.warning(
                "git_command_failed command=%s code=%s",
                argv[1] if len(argv) > 1 else argv[0],
                error.code,
            )
            raise error
        return stdout

    @staticmethod
    def _make_read_only(root: Path) -> None:
        if not root.exists():
            return
        for current, directories, files in os.walk(root):
            current_path = Path(current)
            for name in files:
                target = current_path / name
                if target.is_symlink():
                    # A PR may contain symlinks; never chmod their targets.
                    continue
                _chmod_no_write(target)
            for name in directories:
                target = current_path / name
                if target.is_symlink():
                    continue
                _chmod_no_write(target)
        _chmod_no_write(root)


def _chmod_no_write(path: Path) -> None:
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        path.chmod(mode & ~0o222)
    except OSError as exc:
        logger.warning(
            "checkout_chmod_failed path=%s error_type=%s",
            path.name,
            type(exc).__name__,
        )


def remove_tree(path: Path) -> None:
    """Delete a tree, including a read-only one, without following links.

    Public because the sweeper purges expired debug artifacts with the same
    safety rules (symlinks unlinked, never their targets).
    """
    _remove_tree(path)


def _remove_tree(path: Path) -> None:
    """Delete a tree even when read-only bits were applied, without following links."""
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    for current, directories, files in os.walk(path, topdown=False):
        current_path = Path(current)
        try:
            current_path.chmod(0o700)
        except FileNotFoundError:
            continue
        for name in files:
            target = current_path / name
            try:
                if target.is_symlink():
                    target.unlink()
                else:
                    target.chmod(0o600)
                    target.unlink()
            except FileNotFoundError:
                continue
        for name in directories:
            target = current_path / name
            try:
                if target.is_symlink():
                    target.unlink()
                else:
                    target.chmod(0o700)
                    target.rmdir()
            except FileNotFoundError:
                continue
    path.chmod(0o700)
    path.rmdir()


def _assert_no_secret_fields(value: object, *, location: str = "payload") -> None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).strip().lower()
            if normalized in _FORBIDDEN_INPUT_KEYS:
                raise ValueError(f"forbidden secret field in {location}: {normalized}")
            _assert_no_secret_fields(nested, location=f"{location}.{normalized}")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_no_secret_fields(item, location=location)


__all__ = [
    "STALE_RUN_DIR_AGE",
    "CheckoutAuthError",
    "CheckoutDirtyError",
    "CheckoutError",
    "CheckoutManager",
    "CheckoutService",
    "CheckoutShaNotFoundError",
    "CheckoutSupersededError",
    "CheckoutTimeoutError",
    "RunPaths",
    "classify_git_failure",
    "github_remote_url",
    "remove_tree",
    "sanitize_message",
]
