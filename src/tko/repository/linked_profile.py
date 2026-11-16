from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import posixpath
from pathlib import Path, PurePosixPath
import subprocess
import tomllib
from typing import cast

from loguru import logger

from tko.config.languages_settings import LanguagesSettings
from tko.i18n import Msg
from tko.repository.git_cache import UpdateMode
from tko.repository.remote import Source
from tko.repository.repository import Repository
from tko.repository.repository_data import ConfigDict, ProfileLink, RepositoryData
from tko.util.decoder import Decoder
from tko.util.git_hub_url import GitHubUrl


_PROFILE_INVALID = Msg.text(pt="Perfil inválido: {reason}", en="Invalid profile: {reason}")
_PROFILE_LOAD_FAILED = Msg.text(pt="não foi possível carregar .tko/repository.toml", en="could not load .tko/repository.toml")
_PROFILE_UPDATE_FAILED = Msg.text(
    pt="Falha ao atualizar perfil vinculado. Usando o último perfil válido.",
    en="Failed to update linked profile. Using the last valid profile.",
)


@dataclass(frozen=True)
class LoadedProfile:
    profile: ConfigDict
    link: ProfileLink


class LinkedProfileService:
    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    def load(self, uri: str, refresh_minutes: int = 60, force_git_update: bool = False) -> LoadedProfile:
        github = GitHubUrl.parse(uri)
        if github is None or github.relative_path not in (None, ".tko/repository.toml"):
            raise ValueError(str(_PROFILE_INVALID).format(reason="expected a GitHub repository URL"))
        config_url = github.set_relative_path(".tko/repository.toml")
        previous_mode = self.repo.git_cache.update_mode
        if force_git_update:
            self.repo.git_cache.update_mode = UpdateMode.ALWAYS
            cache_key = github.repository_url if github.branch in (None, "main") else f"{github.repository_url}#branch={github.branch}"
            self.repo.git_cache.updated.pop(cache_key, None)
        try:
            path, ok = self.repo.git_cache.git_hub_url_to_path(config_url, load_git=True)
        finally:
            self.repo.git_cache.update_mode = previous_mode
        if not ok:
            raise ValueError(str(_PROFILE_LOAD_FAILED))
        content = Decoder.load(path)
        profile = self.parse_and_validate(content, github)
        sources = cast(ConfigDict, profile["sources"])
        prof = cast(ConfigDict, sources["prof"])
        index_url = GitHubUrl.parse(cast(str, prof["uri"]))
        if index_url is None or index_url.relative_path is None or not (path.parent.parent / index_url.relative_path).is_file():
            raise ValueError(str(_PROFILE_INVALID).format(reason="professor authoring index does not exist"))
        revision = self._git_revision(path.parent)
        content_hash = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        link = ProfileLink(
            uri=github.branch_tree_url if github.branch is not None else github.repository_url,
            refresh_minutes=refresh_minutes,
            updated_at=datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            revision=revision,
            content_hash=content_hash if not revision else "",
        )
        return LoadedProfile(profile=profile, link=link)

    def parse_and_validate(self, content: str, github: GitHubUrl) -> ConfigDict:
        try:
            parsed: object = tomllib.loads(content)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(str(_PROFILE_INVALID).format(reason=error)) from error
        if not isinstance(parsed, dict):
            raise ValueError(str(_PROFILE_INVALID).format(reason="invalid repository configuration"))
        data = cast(ConfigDict, parsed)
        if data.get("version") != "0.3":
            raise ValueError(str(_PROFILE_INVALID).format(reason="unsupported repository version"))
        raw_profile = data.get("profile")
        if not isinstance(raw_profile, dict):
            raise ValueError(str(_PROFILE_INVALID).format(reason="missing [profile]"))
        teacher = cast(ConfigDict, raw_profile)
        authoring = teacher.get("authoring_source")
        raw_sources = teacher.get("sources")
        if not isinstance(authoring, str) or not authoring:
            raise ValueError(str(_PROFILE_INVALID).format(reason="missing authoring source"))
        if not isinstance(raw_sources, dict) or authoring not in raw_sources:
            raise ValueError(str(_PROFILE_INVALID).format(reason="authoring source is not in sources"))
        sources = cast(ConfigDict, raw_sources)
        remote_sources: ConfigDict = {}
        authoring_index: str | None = None
        for label, raw_source in sources.items():
            if not isinstance(raw_source, dict):
                raise ValueError(str(_PROFILE_INVALID).format(reason=f"invalid source: {label}"))
            source_data = cast(ConfigDict, raw_source)
            source_uri = source_data.get("uri")
            if not isinstance(source_uri, str) or not source_uri:
                raise ValueError(str(_PROFILE_INVALID).format(reason=f"invalid source: {label}"))
            source_github = GitHubUrl.parse(source_uri)
            if label == authoring:
                if source_github is not None:
                    raise ValueError(str(_PROFILE_INVALID).format(reason="authoring source must be local"))
                authoring_index = self._relative_index(source_uri)
            elif source_github is not None:
                if label in {"labs", "prof"}:
                    raise ValueError(str(_PROFILE_INVALID).format(reason=f"reserved source label: {label}"))
                remote_sources[label] = {"uri": Source.from_uri(label, source_uri).path_or_url}
        if authoring_index is None:
            raise ValueError(str(_PROFILE_INVALID).format(reason="missing authoring source"))
        remote_sources["prof"] = {"uri": github.set_relative_path(authoring_index).blob_url}

        local_source = self.repo.data.get_source("labs")
        local_uri = "README.md"
        if local_source is not None:
            if not self.repo.source_resolver.is_local_internal(local_source):
                raise ValueError(str(_PROFILE_INVALID).format(reason="labs must be a local source"))
            local_uri = self.repo.source_resolver.serialize_uri(local_source)
        remote_sources["labs"] = {"uri": local_uri}

        student: ConfigDict = {"authoring_source": "labs", "sources": remote_sources}
        name = teacher.get("name")
        if name is not None:
            if not isinstance(name, str):
                raise ValueError(str(_PROFILE_INVALID).format(reason="invalid profile name"))
            student["name"] = name
        language = teacher.get("language")
        if language is not None:
            if not isinstance(language, str) or language not in LanguagesSettings.default_lang_settings:
                raise ValueError(str(_PROFILE_INVALID).format(reason=f"unsupported language: {language}"))
            student["language"] = language
        audit = teacher.get("audit")
        if audit is not None:
            if not isinstance(audit, dict):
                raise ValueError(str(_PROFILE_INVALID).format(reason="invalid audit config"))
            audit_data = cast(ConfigDict, audit)
            enabled = audit_data.get("enabled")
            interval = audit_data.get("interval_seconds")
            if (enabled is not None and not isinstance(enabled, bool)) or (
                interval is not None and (type(interval) is not int or interval <= 0)
            ):
                raise ValueError(str(_PROFILE_INVALID).format(reason="invalid audit config"))
            student["audit"] = audit_data
        candidate = RepositoryData(self.repo.root_dir)
        candidate.update_profile_from_dict(student)
        return student

    @staticmethod
    def _relative_index(uri: str) -> str:
        path = PurePosixPath(uri)
        normalized = posixpath.normpath(uri)
        if path.is_absolute() or normalized in ("", ".", "..") or normalized.startswith("../"):
            raise ValueError(str(_PROFILE_INVALID).format(reason="authoring index must be inside the professor repository"))
        return normalized

    def apply_loaded(self, loaded: LoadedProfile) -> None:
        self.repo.data.update_profile_from_dict(loaded.profile)
        self.repo.data.link = loaded.link

    def refresh_if_due(self, force: bool = False) -> bool:
        link = self.repo.data.link
        if link is None or not link.uri:
            return False
        if not force and not self._is_due(link):
            return False
        try:
            loaded = self.load(link.uri, refresh_minutes=link.refresh_minutes, force_git_update=force)
            self.apply_loaded(loaded)
            return True
        except Exception as error:
            logger.warning(str(_PROFILE_UPDATE_FAILED))
            logger.debug(error)
            return False

    @staticmethod
    def _git_revision(path: Path) -> str:
        current = path
        while current != current.parent:
            if (current / ".git").exists():
                result = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=current,
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=10,
                )
                if result.returncode == 0:
                    return result.stdout.strip()
                return ""
            current = current.parent
        return ""

    @staticmethod
    def _is_due(link: ProfileLink) -> bool:
        if not link.updated_at:
            return True
        try:
            updated = datetime.fromisoformat(link.updated_at.replace("Z", "+00:00"))
        except ValueError:
            return True
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        return datetime.now(UTC) - updated >= timedelta(minutes=max(1, link.refresh_minutes))
