from __future__ import annotations

import contextlib
import hashlib
import time
from datetime import timedelta
from pathlib import Path

from _pytest.monkeypatch import MonkeyPatch

from tko.repository.git_cache import (
    GitCache,
    GitResult,
    UpdateMode,
)


class GitCacheProbe(GitCache):
    def public_repo_dir(self, url: str) -> Path:
        return self._repo_dir(url)


    def public_lock_path(self, repo_path: Path) -> Path:
        return self._lock_path(repo_path)

    def public_is_expired(self, repo: Path) -> bool:
        return self._is_expired(repo)

    def public_last_fetch_file(self, repo: Path) -> Path:
        return self._last_fetch_file(repo)

    def public_mark_updated(self, repo: Path) -> None:
        self._mark_updated(repo)

    def public_is_valid_repo(self, repo: Path) -> bool:
        return self._is_valid_repo(repo)


def test_branch_cache_uses_separate_checkout(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    cache = GitCache(tmp_path)
    monkeypatch.setattr(cache, "_acquire_lock", no_lock)
    monkeypatch.setattr("tko.repository.git_cache.has_internet", lambda timeout=1: True)
    calls: list[str] = []

    def fake_clone(url: str, path: Path, branch: str | None = None) -> GitResult:
        _ = url
        calls.append(branch or "default")
        path.mkdir(parents=True)
        (path / ".git").mkdir()
        return GitResult(ok=True)

    monkeypatch.setattr(cache, "_clone", fake_clone)
    default_path, default_ok = cache.get_repository_dir("https://github.com/example/course", load_git=True)
    branch_path, branch_ok = cache.get_repository_dir("https://github.com/example/course", load_git=True, branch="2026")
    assert default_ok and branch_ok
    assert default_path != branch_path
    assert calls == ["default", "2026"]


def test_branch_clone_and_update_use_selected_ref(tmp_path: Path) -> None:
    cache = GitCache(tmp_path)
    commands: list[tuple[str, ...]] = []

    def record_git(*args: str, cwd: Path | None = None) -> GitResult:
        _ = cwd
        commands.append(args)
        return GitResult(ok=True)

    cache.git_fn = record_git
    repo = tmp_path / "branch"
    assert cache._clone("https://github.com/example/course", repo, "2026").ok
    assert "--branch" in commands[0]
    assert commands[0][commands[0].index("--branch") + 1] == "2026"
    commands.clear()
    assert cache._update(repo, "2026").ok
    assert ("reset", "--hard", "origin/2026") in commands


def no_lock(path: Path):
    _ = path
    return contextlib.nullcontext()


def git_ok(*args: str, cwd: Path | None = None) -> GitResult:
    _ = (args, cwd)
    return GitResult(ok=True)


def git_fail(*args: str, cwd: Path | None = None) -> GitResult:
    _ = (args, cwd)
    return GitResult(
        ok=False,
        stderr="boom",
    )


def always_true(path: Path) -> bool:
    _ = path
    return True


def always_false(path: Path) -> bool:
    _ = path
    return False


def test_repo_and_lock_paths_are_derived_from_url(
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path)

    url = "https://example.com/repo.git"

    expected = hashlib.blake2b(
        url.encode(),
        digest_size=16,
    ).hexdigest()

    repo_dir = cache.public_repo_dir(url)

    assert repo_dir == tmp_path / expected

    assert (
        cache.public_lock_path(repo_dir)
        == repo_dir.with_suffix(".lock")
    )


def test_clear_cache(
    tmp_path: Path,
) -> None:
    cache = GitCache(tmp_path)

    tmp_path.mkdir(exist_ok=True)

    stale = tmp_path / "old.txt"
    stale.write_text("stale")

    cache.clear_cache()

    assert cache.cache_dir.exists()
    assert not stale.exists()


def test_repo_without_last_fetch_is_expired(
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(
        tmp_path,
        max_age=timedelta(minutes=1),
    )

    repo = tmp_path / "repo"

    repo.mkdir()

    assert cache.public_is_expired(repo)


def test_last_fetch_controls_expiration(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(
        tmp_path,
        max_age=timedelta(seconds=60),
    )

    repo = tmp_path / "repo"
    repo.mkdir()

    cache.public_mark_updated(repo)

    stamp = cache.public_last_fetch_file(repo)

    monkeypatch.setattr(
        time,
        "time",
        lambda: stamp.stat().st_mtime + 30,
    )

    assert not cache.public_is_expired(repo)

    monkeypatch.setattr(
        time,
        "time",
        lambda: stamp.stat().st_mtime + 120,
    )

    assert cache.public_is_expired(repo)


def test_mark_updated_creates_last_fetch(
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path)

    repo = tmp_path / "repo"
    repo.mkdir()

    cache.public_mark_updated(repo)

    assert (
        cache.public_last_fetch_file(repo)
        .exists()
    )


def test_valid_repo_detection(
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path)

    repo = tmp_path / "repo"

    repo.mkdir()

    assert not cache.public_is_valid_repo(repo)

    (repo / ".git").mkdir()

    assert cache.public_is_valid_repo(repo)


def test_initial_clone_failure_returns_none(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path)

    cache.git_fn = git_fail

    monkeypatch.setattr(
        cache,
        "_acquire_lock",
        no_lock,
    )

    monkeypatch.setattr(
        "tko.repository.git_cache.has_internet",
        lambda timeout=1: True,
    )

    result = cache.get_repository_dir(
        "https://example.com/repo.git",
        load_git=True,
    )

    assert result == (cache.public_repo_dir("https://example.com/repo.git"), False)


def test_never_mode_does_not_check_network_or_clone(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path, update_mode=UpdateMode.NEVER)
    network_checked = False

    def fail_if_checked(timeout: int = 1) -> bool:
        nonlocal network_checked
        _ = timeout
        network_checked = True
        return True

    monkeypatch.setattr("tko.repository.git_cache.has_internet", fail_if_checked)

    repo, found = cache.get_repository_dir("https://example.com/repo.git", load_git=True)

    assert found is False
    assert repo == cache.public_repo_dir("https://example.com/repo.git")
    assert network_checked is False


def test_successful_clone_marks_updated(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path)

    url = "https://example.com/repo.git"

    monkeypatch.setattr(
        cache,
        "_acquire_lock",
        no_lock,
    )

    monkeypatch.setattr(
        "tko.repository.git_cache.has_internet",
        lambda timeout=1: True,
    )

    def fake_clone(
        clone_url: str,
        path: Path,
    ) -> GitResult:
        _ = clone_url

        path.mkdir(parents=True)
        (path / ".git").mkdir()

        return GitResult(ok=True)

    monkeypatch.setattr(
        cache,
        "_clone",
        fake_clone,
    )

    repo, ok = cache.get_repository_dir(url, load_git=True)

    assert ok is True

    assert (
        cache.public_last_fetch_file(repo)
        .exists()
    )

    assert url in cache.updated


def test_expired_repository_is_updated(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(
        tmp_path,
        update_mode=UpdateMode.IF_OLDER,
    )

    url = "https://example.com/repo.git"

    repo = cache.public_repo_dir(url)

    repo.mkdir(parents=True)
    (repo / ".git").mkdir()

    called = False

    monkeypatch.setattr(
        cache,
        "_acquire_lock",
        no_lock,
    )

    monkeypatch.setattr(
        cache,
        "_is_expired",
        always_true,
    )

    monkeypatch.setattr(
        "tko.repository.git_cache.has_internet",
        lambda timeout=1: True,
    )

    def fake_update(path: Path) -> GitResult:
        nonlocal called

        called = True

        return GitResult(ok=True)

    monkeypatch.setattr(
        cache,
        "_update",
        fake_update,
    )

    cache.get_repository_dir(url, load_git=True)

    assert called


def test_non_expired_repository_is_marked_updated(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(
        tmp_path,
        update_mode=UpdateMode.IF_OLDER,
    )

    url = "https://example.com/repo.git"

    repo = cache.public_repo_dir(url)

    repo.mkdir(parents=True)
    (repo / ".git").mkdir()

    monkeypatch.setattr(
        cache,
        "_acquire_lock",
        no_lock,
    )

    monkeypatch.setattr(
        cache,
        "_is_expired",
        always_false,
    )

    monkeypatch.setattr(
        "tko.repository.git_cache.has_internet",
        lambda timeout=1: True,
    )

    cache.get_repository_dir(url, load_git=True)

    assert url in cache.updated


def test_fresh_cached_repository_does_not_check_network(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(tmp_path, update_mode=UpdateMode.IF_OLDER)
    url = "https://example.com/repo.git"
    repo = cache.public_repo_dir(url)
    (repo / ".git").mkdir(parents=True)
    cache.public_mark_updated(repo)

    def fail_if_checked(_timeout: int = 1) -> bool:
        raise AssertionError("fresh cache must not probe the network")

    monkeypatch.setattr("tko.repository.git_cache.has_internet", fail_if_checked)

    assert cache.get_repository_dir(url, load_git=True) == (repo, True)
    assert url in cache.updated


def test_failed_update_is_added_to_avoid(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    cache = GitCacheProbe(
        tmp_path,
        update_mode=UpdateMode.IF_OLDER,
    )

    url = "https://example.com/repo.git"

    repo = cache.public_repo_dir(url)

    repo.mkdir(parents=True)
    (repo / ".git").mkdir()

    monkeypatch.setattr(
        cache,
        "_acquire_lock",
        no_lock,
    )

    monkeypatch.setattr(
        cache,
        "_is_expired",
        always_true,
    )

    monkeypatch.setattr(
        "tko.repository.git_cache.has_internet",
        lambda timeout=1: True,
    )

    monkeypatch.setattr(
        cache,
        "_update",
        lambda path: GitResult( ok=False, stderr="boom", ), # type: ignore
    )

    cache.get_repository_dir(url, load_git=True)

    assert url in cache.avoid
