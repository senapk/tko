import asyncio
from pathlib import Path

from tko.config.settings import Settings
from tko.repository.repository import Repository
from tko.ui_textual.app import TkoApp


def test_uppercase_v_opens_versions_after_language_change(tmp_path: Path) -> None:
    settings: Settings = Settings(tmp_path)
    repo: Repository = Repository(tmp_path, settings.rs, None, recursive_search=False)

    class VersionsApp(TkoApp):
        versions_opened: int = 0

        def _open_versions(self) -> None:
            self.versions_opened += 1

    async def exercise() -> None:
        app: VersionsApp = VersionsApp(settings, repo, None)
        async with app.run_test() as pilot:
            await pilot.press("V")
            assert app.versions_opened == 1
            await pilot.press("I", "V")
            assert app.versions_opened == 2

    asyncio.run(exercise())
