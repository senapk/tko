from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from _pytest.monkeypatch import MonkeyPatch

from tko.config.run_settings import RunSettings
from tko.config.settings import Settings
from tko.repository.git_cache import GitCache
from tko.repository.linked_profile import LinkedProfileService, LoadedProfile
from tko.repository.repository import Repository
from tko.repository.repository_config import RepositoryLoader, dumps_repository_toml
from tko.repository.repository_data import ConfigDict, ProfileLink
from tko.repository.repository_starter import RepositoryStarter
from tko.util.console import Console
from tko.util.git_hub_url import GitHubUrl


TEACHER_URL = "https://github.com/example/course"


def teacher_github() -> GitHubUrl:
    github = GitHubUrl.parse(TEACHER_URL)
    assert github is not None
    return github


def make_repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path, RunSettings(changedir=tmp_path), git_cache=None, recursive_search=False)


def teacher_config(language: str = "java") -> str:
    return f"""
version = "0.3"

[profile]
name = "POO 2026.2"
authoring_source = "course"
language = "{language}"

[profile.audit]
enabled = true
interval_seconds = 20

[profile.sources.course]
uri = "content/README.md"

[profile.sources.local_extra]
uri = "other/README.md"

[profile.sources.poo]
uri = "https://github.com/another/poo/blob/main/README.md"

[preferences]
lang = "py"
side = "left"

[state]
selected = "private-task"

[link]
uri = "https://github.com/upstream/course"
"""


def test_teacher_repository_becomes_student_profile(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    repo.data.flags["side"] = "right"
    repo.data.selected = "current-task"
    profile = LinkedProfileService(repo).parse_and_validate(teacher_config(), teacher_github())
    LinkedProfileService(repo).apply_loaded(
        loaded_profile(profile, TEACHER_URL)
    )

    sources = cast(ConfigDict, profile["sources"])
    assert profile["authoring_source"] == "labs"
    assert cast(ConfigDict, sources["labs"])["uri"] == "README.md"
    assert cast(ConfigDict, sources["prof"])["uri"] == f"{TEACHER_URL}/blob/main/content/README.md"
    assert cast(ConfigDict, sources["poo"])["uri"] == "https://github.com/another/poo/blob/main/README.md"
    assert "local_extra" not in sources
    assert repo.data.profile_name == "POO 2026.2"
    assert repo.data.profile_language == "java"
    assert repo.data.audit.enabled is True
    assert repo.data.flags["side"] == "right"
    assert repo.data.selected == "current-task"


def loaded_profile(profile: ConfigDict, uri: str) -> LoadedProfile:
    return LoadedProfile(profile=profile, link=ProfileLink(uri=uri))


def test_rejects_invalid_teacher_config_without_changing_student(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    before = repo.data.to_dict()
    service = LinkedProfileService(repo)
    with pytest.raises(ValueError, match="reserved source label"):
        service.parse_and_validate(
            teacher_config().replace("[profile.sources.poo]", "[profile.sources.prof]"),
            teacher_github(),
        )
    with pytest.raises(ValueError, match="inside the professor repository"):
        service.parse_and_validate(teacher_config().replace("content/README.md", "../README.md"), teacher_github())
    with pytest.raises(ValueError, match="unsupported repository version"):
        service.parse_and_validate(teacher_config().replace('version = "0.3"', 'version = "0.1"'), teacher_github())
    assert repo.data.to_dict() == before


def fake_git_config(monkeypatch: MonkeyPatch, config_file: Path) -> None:
    authoring_index = config_file.parent.parent / "content" / "README.md"
    authoring_index.parent.mkdir(parents=True, exist_ok=True)
    authoring_index.write_text("# Professor\n", encoding="utf-8")

    def git_hub_url_to_path(self: GitCache, url: GitHubUrl, load_git: bool = False) -> tuple[Path, bool]:
        _ = (self, load_git)
        assert url.relative_path == ".tko/repository.toml"
        return config_file, config_file.is_file()
    monkeypatch.setattr(GitCache, "git_hub_url_to_path", git_hub_url_to_path)


def test_load_and_refresh_preserve_local_state(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    config_file = tmp_path / "teacher" / ".tko" / "repository.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(teacher_config(), encoding="utf-8")
    fake_git_config(monkeypatch, config_file)
    service = LinkedProfileService(repo)
    loaded = service.load(TEACHER_URL)
    service.apply_loaded(loaded)
    assert repo.data.link is not None
    assert repo.data.link.uri == TEACHER_URL
    assert repo.data.link.refresh_minutes == 60
    assert repo.data.link.content_hash.startswith("sha256:")
    assert "prof" in repo.sources
    repo.data.link.updated_at = "2000-01-01T00:00:00Z"
    repo.data.selected = "keep-me"
    repo.flags.panel.set_value("logs")
    RepositoryLoader(repo).save(force=True)

    config_file.write_text(teacher_config("py").replace("enabled = true", "enabled = false"), encoding="utf-8")
    RepositoryLoader(repo).load()
    assert repo.data.profile_language == "py"
    assert repo.data.audit.enabled is False
    assert repo.data.selected == "keep-me"
    assert repo.data.flags["panel"] == "logs"
    assert repo.data.link is not None
    assert repo.data.link.uri == TEACHER_URL


def test_failed_refresh_keeps_last_valid_profile(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    config_file = tmp_path / "teacher" / ".tko" / "repository.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(teacher_config(), encoding="utf-8")
    fake_git_config(monkeypatch, config_file)
    service = LinkedProfileService(repo)
    service.apply_loaded(service.load(TEACHER_URL))
    before = repo.data.to_dict()
    config_file.write_text("invalid toml =", encoding="utf-8")
    assert service.refresh_if_due(force=True) is False
    assert repo.data.to_dict() == before


def test_selected_branch_is_used_for_link_and_prof(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    config_file = tmp_path / "teacher" / ".tko" / "repository.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(teacher_config(), encoding="utf-8")
    fake_git_config(monkeypatch, config_file)
    branch_url = f"{TEACHER_URL}/tree/2026"
    loaded = LinkedProfileService(repo).load(branch_url)
    assert loaded.link.uri == branch_url
    sources = cast(ConfigDict, loaded.profile["sources"])
    assert cast(ConfigDict, sources["prof"])["uri"] == f"{TEACHER_URL}/blob/2026/content/README.md"


def test_dumps_student_config_keeps_link_and_local_source(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    service = LinkedProfileService(repo)
    profile = service.parse_and_validate(teacher_config(), teacher_github())
    service.apply_loaded(loaded_profile(profile, TEACHER_URL))
    text = dumps_repository_toml(repo.data.to_dict())
    assert '[link]\nuri = "https://github.com/example/course"' in text
    assert '[profile.sources.labs]\nuri = "README.md"' in text
    assert '[profile.sources.prof]\nuri = "https://github.com/example/course/blob/main/content/README.md"' in text


def test_init_creates_linked_student_repository(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    student = tmp_path / "student"
    student.mkdir()
    teacher_config_file = tmp_path / "teacher" / ".tko" / "repository.toml"
    teacher_config_file.parent.mkdir(parents=True)
    teacher_config_file.write_text(teacher_config(), encoding="utf-8")
    fake_git_config(monkeypatch, teacher_config_file)
    settings = Settings(tmp_path / "settings")
    settings.rs.changedir = student
    with Console.capture() as _:
        assert RepositoryStarter(settings, language=None, skip_add_remote=False, profile_uri=TEACHER_URL).execute()
    assert (student / ".tko" / "repository.toml").is_file()
    assert (student / "README.md").is_file()
    assert (student / "labs").is_dir()
    loaded = make_repo(student)
    RepositoryLoader(loaded).load()
    assert loaded.data.authoring_source == "labs"
    assert set(loaded.sources) == {"labs", "prof", "poo"}
    assert loaded.data.link is not None
    assert loaded.data.link.uri == TEACHER_URL
