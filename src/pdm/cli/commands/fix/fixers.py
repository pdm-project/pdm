import abc
import shutil
from pathlib import Path

from pdm.project import Project
from pdm.termui import Verbosity


class BaseFixer(abc.ABC):
    """Base class for fixers"""

    # A unique identifier for the fixer
    identifier: str
    # A boolean flag to indicate if the problem is breaking
    breaking: bool = False

    def __init__(self, project: Project) -> None:
        self.project = project

    def log(self, message: str, verbosity: Verbosity = Verbosity.DETAIL) -> None:
        self.project.core.ui.echo(message, verbosity=verbosity)

    @abc.abstractmethod
    def get_message(self) -> str:
        """Return a description of the problem"""

    @abc.abstractmethod
    def fix(self) -> None:
        """Perform the fix"""

    @abc.abstractmethod
    def check(self) -> bool:
        """Check if the problem exists"""


class ProjectPluginFixer(BaseFixer):
    """Move project plugins to the cache directory."""

    identifier = "project-plugins"

    @property
    def old_plugin_dir(self) -> Path:
        return self.project.root / ".pdm-plugins"

    def get_message(self) -> str:
        return "Project plugins need to be moved from [info].pdm-plugins[/] to the PDM cache directory."

    def check(self) -> bool:
        return self.old_plugin_dir.is_dir()

    def fix(self) -> None:
        plugin_root = self.project.project_plugins_dir
        self.log(
            f"Moving .pdm-plugins to {plugin_root.as_posix()}...",
            verbosity=Verbosity.DETAIL,
        )
        plugin_root.parent.mkdir(parents=True, exist_ok=True)
        if plugin_root.exists():
            if plugin_root.is_dir():
                shutil.rmtree(plugin_root)
            else:
                plugin_root.unlink()
        shutil.move(self.old_plugin_dir, plugin_root)
