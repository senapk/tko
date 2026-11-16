"""Behavioral coverage of the unified CLI and its path contracts."""
from pathlib import Path

import pytest
from click.testing import Result
from typer.main import get_command
from typer.testing import CliRunner

from tko.__main__ import app
from tko.config.run_settings import RunSettings
from tko.config.settings import Settings
from tko.enums.diff_mode import DiffMode
from tko.game.task import Task
from tko.repository.repository import Repository
from tko.repository.git_cache import GitCache
from tko.repository.repository_config import RepositoryLoader
from tko.repository.remote import Source
from tko.repository.source_actions import SourceActions
from tko.repository.task_data_format import FORMAT_BYTES, FORMAT_FILE
from tko.util.console import Console
from tko.util.param import Param
from tko.util.git_hub_url import GitHubUrl
from _pytest.monkeypatch import MonkeyPatch


def workspace(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".tko").mkdir()
    (root / ".tko" / "repository.toml").write_text(
        'version = "0.3"\n[profile]\nauthoring_source = "course"\n'
        '[profile.sources.course]\nuri = "README.md"\n', encoding="utf-8",
    )
    (root / ".tko" / FORMAT_FILE).write_bytes(FORMAT_BYTES)
    (root / "README.md").write_text('# Course\n## Tasks\n- [ ] `eval=diff` [Task](labs/task/README.md)\n')
    activity: Path = root / "labs/task"
    activity.mkdir(parents=True)
    (activity / "README.md").write_text('# Task\n\n```toml\n[[tests]]\ninput = "1"\noutput = "2"\n```\n')
    (activity / "nested").mkdir()
    (activity / "nested/solver.py").write_text("print(2)\n")
    return activity


def invoke(root: Path, args: list[str], input: str | None = None) -> Result:
    return CliRunner().invoke(app, ["-S", str(root / "settings"), "-O", *args], input=input)


def test_command_tree_has_only_canonical_names() -> None:
    from click import Group

    root = get_command(app)
    assert isinstance(root, Group)
    assert set(root.commands) == {
        "run", "open", "review", "update", "uninstall", "task", "repo", "config",
        "collect", "build", "tests", "tool", "git",
    }
    task = root.commands["task"]
    assert isinstance(task, Group)
    assert set(task.commands) == {"check", "show", "open", "down"}
    build = root.commands["build"]
    assert isinstance(build, Group)
    assert set(build.commands) == {"task", "index", "download"}
    tests = root.commands["tests"]
    assert isinstance(tests, Group)
    assert set(tests.commands) == {"list", "convert", "update-outputs"}
    repo = root.commands["repo"]
    assert isinstance(repo, Group)
    assert {"init", "list", "migrate", "profile", "source", "audit"} == set(repo.commands)
    audit = repo.commands["audit"]
    assert isinstance(audit, Group)
    assert set(audit.commands) == {"init", "on", "off", "status"}

    tool = root.commands["tool"]
    assert isinstance(tool, Group)
    assert {"timeline", "unpack", "mdpp", "older", "diff", "rebase", "filter", "html"} == set(tool.commands)
    git = root.commands["git"]
    assert isinstance(git, Group)
    assert set(git.commands) == {"sync", "reset-to-remote"}


@pytest.mark.parametrize("args", [
    ["util"], ["reset"], ["cache", "clear"], ["profile", "status"], ["source", "list"], ["self-update"], ["class"], ["class", "pull"], ["collect", "task"], ["class", "tasks"],
    ["class", "skills"], ["source", "rm"], ["source", "set-authoring"], ["tool", "tests"], ["tool", "pull"],
    ["--lang", "pt"], ["run", "--lang", "py"], ["run", "--diff", "side"],
    ["run", "--failures", "all"], ["run", "-f"], ["init", "--skip-remotes"],
    ["tool", "migrate", "--apply"], ["tool", "diff", "a", "b", "--text"],
    ["tool", "diff", "a", "b", "--path"], ["tool", "rebase", "x", "--relative", "y"],
    ["task", "list"],
    ["build", "index", "sync"], ["build", "index", "pull"],
    ["task", "build"], ["build", "tests"], ["tool", "preview"], ["index", "build"],
    ["index", "download"], ["index", "update"],
])
def test_removed_interfaces_are_rejected(tmp_path: Path, args: list[str]) -> None:
    assert invoke(tmp_path, args).exit_code == 2


@pytest.mark.parametrize("args", [
    ["run", "--side", "--down"], ["run", "--all", "--none"],
    ["config", "set", "--side", "--down"],
    ["tool", "diff", "a", "b", "--side", "--down"],
    ["tool", "diff", "a", "b", "--input-type", "invalid"], ["config", "source", "set", "course"],
])
def test_invalid_options_are_rejected(tmp_path: Path, args: list[str]) -> None:
    assert invoke(tmp_path, args).exit_code == 2


@pytest.mark.parametrize("relative", [False, True])
def test_changedir_controls_migration_and_restores_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: bool) -> None:
    workspace(tmp_path / "repo")
    marker: Path = tmp_path / "repo/.tko" / FORMAT_FILE
    marker.unlink()
    monkeypatch.chdir(tmp_path)
    selected: str = "repo" if relative else str(tmp_path / "repo")
    preview: Result = invoke(tmp_path, ["-C", selected, "repo", "migrate", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert not marker.exists()
    result: Result = invoke(tmp_path, ["-C", selected, "repo", "migrate"])
    assert result.exit_code == 0, result.output
    assert marker.read_bytes() == FORMAT_BYTES
    assert Path.cwd() == tmp_path


def test_changedir_preserves_settings_base_and_restores_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    activity: Path = workspace(tmp_path / "repo")
    monkeypatch.chdir(tmp_path)
    result: Result = CliRunner().invoke(app, ["-S", "settings", "-C", "repo", "config", "set", "--down"])
    assert result.exit_code == 0, result.output
    settings: Settings = Settings(tmp_path / "settings")
    settings.load_settings()
    assert settings.app.diff_mode == DiffMode.DOWN
    assert not (tmp_path / "repo/settings").exists()
    failed: Result = invoke(tmp_path, ["-C", str(activity), "task", "show", "missing"])
    assert failed.exit_code == 2
    assert Path.cwd() == tmp_path
    missing_dir: Result = invoke(tmp_path, ["-C", "missing", "task", "list"])
    assert missing_dir.exit_code == 2
    assert Path.cwd() == tmp_path


@pytest.mark.parametrize("relative_path", ["labs/task", "labs/task/README.md", "labs/task/nested/solver.py"])
def test_show_resolves_explicit_activity_paths(tmp_path: Path, relative_path: str) -> None:
    workspace(tmp_path / "repo")
    with Console.capture() as output:
        result: Result = invoke(tmp_path, ["-C", str(tmp_path / "repo"), "task", "show", relative_path])
    assert result.exit_code == 0, result.output
    assert "Task: course@labs/task" in output.getvalue()
    assert "Select an element" not in result.output


def test_show_absolute_path_finds_repository_from_outside(tmp_path: Path) -> None:
    activity: Path = workspace(tmp_path / "repo")
    with Console.capture() as output:
        result: Result = invoke(tmp_path, ["-C", str(tmp_path), "task", "show", str(activity)])
    assert result.exit_code == 0, result.output
    assert "Task: course@labs/task" in output.getvalue()


@pytest.mark.parametrize("command", ["show"])
def test_current_subdirectory_and_root_selection(tmp_path: Path, command: str) -> None:
    activity: Path = workspace(tmp_path / "repo")
    current: Result = invoke(tmp_path, ["-C", str(activity / "nested"), "task", command])
    assert current.exit_code == 0, current.output
    assert "Select an element" not in current.output
    selected: Result = invoke(tmp_path, ["-C", str(tmp_path / "repo"), "task", command], input="1\n")
    assert selected.exit_code == 0, selected.output
    assert "Select an element" in selected.output
    cancelled: Result = invoke(tmp_path, ["-C", str(tmp_path / "repo"), "task", command], input="q\n")
    assert cancelled.exit_code == 0
    assert "No materialized task selected" in cancelled.output


def test_fzf_explicitly_overrides_current_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    activity: Path = workspace(tmp_path / "repo")
    calls: list[list[tuple[str, str]]] = []

    def choose(elements: list[tuple[str, str]], pattern: str | None = None, selected: str | None = None) -> str:
        calls.append(elements)
        return elements[0][0]

    monkeypatch.setattr("tko.cli.task_selector.select_with_fzf", choose)
    with Console.capture() as output:
        result: Result = invoke(tmp_path, ["-C", str(activity), "task", "show", "--fzf"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert "Task: course@labs/task" in output.getvalue()


@pytest.mark.parametrize("command", ["show", "open"])
def test_paths_cannot_be_combined_with_fzf(tmp_path: Path, command: str) -> None:
    activity: Path = workspace(tmp_path / "repo")
    result: Result = invoke(tmp_path, ["task", command, str(activity), "--fzf"])
    assert result.exit_code == 2
    assert "cannot be combined" in result.output
    missing: Result = invoke(tmp_path, ["task", command, str(tmp_path / "missing")])
    assert missing.exit_code == 2


def test_tests_accepts_multiple_standalone_paths(tmp_path: Path) -> None:
    first: Path = workspace(tmp_path / "repo1") / "README.md"
    second: Path = workspace(tmp_path / "repo2") / "README.md"
    result: Result = invoke(tmp_path, ["-C", str(tmp_path), "tests", "list", str(first), str(second)])
    assert result.exit_code == 0, result.output
    assert result.output.count("1 test(s)") == 2


def test_graph_only_does_not_print_task_details(tmp_path: Path) -> None:
    activity: Path = workspace(tmp_path / "repo")
    with Console.capture() as output:
        result: Result = invoke(tmp_path, ["task", "show", str(activity), "--graph-only"])
    assert result.exit_code == 0, result.output
    assert "Task:" not in output.getvalue() and "Files:" not in output.getvalue()


@pytest.mark.parametrize("explicit", [False, True])
def test_task_open_uses_paths_and_configured_diff_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    activity: Path = workspace(tmp_path / "repo")
    observed: list[tuple[list[Path], DiffMode, bool]] = []

    class FakeRun:
        def __init__(self, settings: Settings, target_list: list[Path], param: Param.Basic, language: str | None, repo: Repository) -> None:
            observed.append((target_list, param.diff_mode, param.filter))
        def set_task(self, rep: Repository, task: Task) -> None:
            assert task.basic.full_key == "course@labs/task"
        def set_tui(self) -> None:
            pass
        def execute(self) -> None:
            pass

    monkeypatch.setattr("tko.cmds.cmd_run.Run", FakeRun)
    args: list[str] = ["-C", str(activity), "task", "open", "--filter"]
    if explicit:
        args.extend(["README.md", "nested/solver.py"])
    result: Result = invoke(tmp_path, args)
    assert result.exit_code == 0, result.exception
    expected: list[Path] = [Path("README.md"), Path("nested/solver.py")] if explicit else [activity]
    assert observed == [(expected, DiffMode.SIDE, True)]


@pytest.mark.parametrize("option", [["--index", "1"], ["-i", "1"], ["--diff", "down"], ["-d", "down"]])
def test_task_open_rejects_run_only_options(tmp_path: Path, option: list[str]) -> None:
    result: Result = invoke(tmp_path, ["task", "open", *option])

    assert result.exit_code == 2


def test_source_combined_update_is_atomic(tmp_path: Path) -> None:
    repo: Repository = Repository(tmp_path / "repo", RunSettings(), None, recursive_search=False)
    settings: Settings = Settings(tmp_path / "settings")
    repo.data.set_source(Source.from_uri("second", "second/README.md"))
    RepositoryLoader(repo).save(force=True)
    original: bytes = repo.paths.config_file.read_bytes()
    outside: Path = tmp_path / "outside.md"
    outside.write_text("# External\n")
    actions: SourceActions = SourceActions(settings, repo)
    assert not actions.update_source("second", str(outside), authoring=True)
    assert repo.paths.config_file.read_bytes() == original
    source: Source | None = repo.data.get_source("second")
    assert source is not None and source.path_or_url == "second/README.md"
    assert repo.data.authoring_source == "labs"
    assert actions.update_source("second", "new/README.md", authoring=True)
    loaded: Repository = Repository(repo.root_dir, RunSettings(), None, recursive_search=False)
    RepositoryLoader(loaded).load()
    assert loaded.data.authoring_source == "second"
    updated: Source | None = loaded.data.get_source("second")
    assert updated is not None and updated.path_or_url == "new/README.md"


@pytest.mark.parametrize(
    ("failures_option", "expected_count"),
    [([], "first"), (["--all"], "all"), (["--none"], "none")],
)
@pytest.mark.parametrize(
    ("diff_option", "expected_mode"),
    [([], DiffMode.SIDE), (["--side"], DiffMode.SIDE), (["--down"], DiffMode.DOWN)],
)
def test_run_propagates_explicit_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures_option: list[str],
    expected_count: str,
    diff_option: list[str],
    expected_mode: DiffMode,
) -> None:
    from tko.enums.diff_count import DiffCount

    observed: list[tuple[DiffMode, DiffCount, bool, str | None]] = []

    class FakeRun:
        def __init__(self, settings: Settings, targets: list[Path], param: Param.Basic, language: str | None, repo: Repository | None) -> None:
            observed.append((param.diff_mode, param.diff_count, param.filter, language))
        def execute(self) -> None:
            pass

    monkeypatch.setattr("tko.cmds.cmd_run.Run", FakeRun)
    result: Result = invoke(
        tmp_path,
        ["-C", str(tmp_path), "run", "--language", "py", *diff_option, *failures_option, "-F"],
    )
    assert result.exit_code == 0, result.exception
    expected: dict[str, DiffCount] = {"first": DiffCount.FIRST, "all": DiffCount.ALL, "none": DiffCount.NONE}
    assert observed == [(expected_mode, expected[expected_count], True, "py")]


def test_config_reset_restores_defaults(tmp_path: Path) -> None:
    changed: Result = invoke(tmp_path, ["config", "set", "--down", "--editor", "custom-editor"])
    assert changed.exit_code == 0
    reset: Result = invoke(tmp_path, ["config", "reset", "settings"])
    assert reset.exit_code == 0, reset.output
    loaded: Settings = Settings(tmp_path / "settings")
    loaded.load_settings()
    defaults: Settings = Settings(None)
    assert loaded.app.diff_mode == defaults.app.diff_mode
    assert loaded.app.editor == defaults.app.editor


def test_cache_clear_only_removes_global_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache: Path = tmp_path / "cache"
    cache.mkdir()
    (cache / "cached-data").write_text("cached")
    activity: Path = workspace(tmp_path / "repo")

    def global_cache() -> Path:
        return cache

    monkeypatch.setattr("tko.config.user_data.UserData.global_cache_dir", global_cache)
    result: Result = invoke(tmp_path, ["config", "reset", "cache"])
    assert result.exit_code == 0, result.output
    assert cache.is_dir() and list(cache.iterdir()) == []
    assert (activity / "README.md").is_file()


def test_collect_routes_reports_with_their_parameters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[Path], str, str | None, str | None]] = []

    def tasks(rs: RunSettings, git_dir_list: list[Path], tasks_path: str) -> None:
        calls.append((git_dir_list, tasks_path, None, None))

    def skills(rs: RunSettings, git_dir_list: list[Path], skills_path: str, remote_index: str, prog_lang: str) -> None:
        calls.append((git_dir_list, skills_path, remote_index, prog_lang))

    monkeypatch.setattr("tko.collect.collect_many.CollectMany.load_tasks", tasks)
    monkeypatch.setattr("tko.collect.collect_many.CollectMany.load_skills", skills)
    task_result: Result = invoke(tmp_path, ["collect", "tasks", "student1", "student2", "--csv", "tasks.csv"])
    skill_result: Result = invoke(tmp_path, ["collect", "skills", "student1", "--csv", "skills.csv", "--source", "course", "--language", "py"])
    assert task_result.exit_code == skill_result.exit_code == 0
    assert calls == [([Path("student1"), Path("student2")], "tasks.csv", None, None), ([Path("student1")], "skills.csv", "course", "py")]


def test_collect_repo_requires_repository(tmp_path: Path) -> None:
    result: Result = invoke(tmp_path, ["-C", str(tmp_path), "collect", "repo", "--json"])
    assert result.exit_code == 1
    assert "No TKO repository found" in result.output


def test_git_reset_routes_paths_and_threads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tko.git.reset_remote import ResetResult

    observed: list[tuple[list[Path], int]] = []

    def reset_many(paths: list[Path], threads: int) -> list[ResetResult]:
        observed.append((paths, threads))
        return [ResetResult(path, True, "ok") for path in paths]

    monkeypatch.setattr("tko.cli.cli_git.RemoteReset.reset_many", reset_many)
    result: Result = invoke(tmp_path, ["git", "reset-to-remote", "one", "two", "--threads", "4"])
    assert result.exit_code == 0, result.output
    assert observed == [([Path("one"), Path("two")], 4)]


def test_config_source_uses_selected_repository(tmp_path: Path) -> None:
    repo_dir: Path = tmp_path / "repo"
    workspace(repo_dir)
    added: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "source", "add", "extra", "extra/README.md"])
    assert added.exit_code == 0, added.output
    changed: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "source", "set", "extra", "--uri", "new/README.md", "--authoring"])
    assert changed.exit_code == 0, changed.output
    loaded: Repository = Repository(repo_dir, RunSettings(), None, recursive_search=False)
    RepositoryLoader(loaded).load()
    source: Source | None = loaded.data.get_source("extra")
    assert source is not None and source.path_or_url == "new/README.md"
    assert loaded.data.authoring_source == "extra"
    assert not (tmp_path / ".tko").exists()


def test_config_profile_uses_selected_repository(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    repo_dir: Path = tmp_path / "repo"
    workspace(repo_dir)
    teacher_config: Path = tmp_path / "teacher" / ".tko" / "repository.toml"
    teacher_config.parent.mkdir(parents=True)
    teacher_config.write_text(
        'version = "0.3"\n[profile]\nname = "Teacher"\nauthoring_source = "course"\n'
        'language = "py"\n[profile.sources.course]\nuri = "README.md"\n', encoding="utf-8",
    )
    (teacher_config.parent.parent / "README.md").write_text("# Teacher\n", encoding="utf-8")

    def fake_git_config(self: GitCache, url: GitHubUrl, load_git: bool = False) -> tuple[Path, bool]:
        _ = (self, load_git)
        assert url.relative_path == ".tko/repository.toml"
        return teacher_config, True

    monkeypatch.setattr(GitCache, "git_hub_url_to_path", fake_git_config)
    teacher_url = "https://github.com/example/course"
    linked: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "profile", "link", teacher_url])
    assert linked.exit_code == 0, linked.output
    loaded: Repository = Repository(repo_dir, RunSettings(), None, recursive_search=False)
    RepositoryLoader(loaded).load()
    assert loaded.data.link is not None
    assert loaded.data.link.uri == teacher_url
    assert loaded.data.authoring_source == "labs"
    assert "prof" in loaded.sources
    status: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "profile", "status"])
    assert status.exit_code == 0, status.output
    teacher_config.write_text(teacher_config.read_text().replace('language = "py"', 'language = "java"'))
    updated: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "profile", "update"])
    assert updated.exit_code == 0, updated.output
    RepositoryLoader(loaded).load()
    assert loaded.data.profile_language == "java"
    unlinked: Result = invoke(tmp_path, ["-C", str(repo_dir), "repo", "profile", "unlink"])
    assert unlinked.exit_code == 0, unlinked.output
    RepositoryLoader(loaded).load()
    assert loaded.data.link is None
    assert loaded.data.profile_language == "java"
    assert not (tmp_path / ".tko").exists()
