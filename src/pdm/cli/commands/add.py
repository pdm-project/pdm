from __future__ import annotations

import argparse
from typing import TYPE_CHECKING

from pdm.cli.commands.base import BaseCommand
from pdm.cli.filters import GroupSelection
from pdm.cli.hooks import HookManager
from pdm.cli.options import (
    dry_run_option,
    frozen_lockfile_option,
    install_group,
    lockfile_option,
    override_option,
    packages_group,
    prerelease_option,
    save_strategy_group,
    skip_option,
    unconstrained_option,
    update_strategy_group,
    venv_option,
)
from pdm.exceptions import PdmUsageError

if TYPE_CHECKING:
    from collections.abc import Collection

    from pdm.models.requirements import Requirement
    from pdm.project import Project


class Command(BaseCommand):
    """Add requirements, update the lockfile, and install the target group"""

    arguments = (
        *BaseCommand.arguments,
        lockfile_option,
        frozen_lockfile_option,
        save_strategy_group,
        override_option,
        update_strategy_group,
        prerelease_option,
        unconstrained_option,
        packages_group,
        install_group,
        dry_run_option,
        venv_option,
        skip_option,
    )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.epilog = (
            "Writes the requested requirements to pyproject.toml, resolves them with the previously locked groups, "
            "and updates the lockfile. The target dependency group is added to the locked groups; a new lockfile "
            "includes the default and target groups. Installs packages from the target group without removing "
            "unrelated installed packages. Use --no-sync to leave the environment unchanged. "
            "Use --no-save to install without writing project files."
        )
        parser.add_argument(
            "-d",
            "--dev",
            default=False,
            action="store_true",
            help="Add packages into dev dependencies",
        )
        parser.add_argument("-G", "--group", help="Specify the target dependency group to add into")
        parser.add_argument(
            "--no-sync",
            dest="sync",
            default=True,
            action="store_false",
            help="Only write pyproject.toml and do not sync the working set",
        )

        parser.add_argument(
            "--no-save",
            action="store_true",
            help="Install the packages without updating pyproject.toml or the lockfile",
        )

    def handle(self, project: Project, options: argparse.Namespace) -> None:
        if options.editables and options.no_editable:
            raise PdmUsageError("`--no-editable` cannot be used with `-e/--editable`")
        self.do_add(
            project,
            selection=GroupSelection.from_options(project, options),
            sync=options.sync,
            no_save=options.no_save,
            save=options.save_strategy or project.config["strategy.save"],
            strategy=options.update_strategy or project.config["strategy.update"],
            editables=options.editables,
            packages=options.packages,
            unconstrained=options.unconstrained,
            no_editable=options.no_editable,
            no_self=options.no_self,
            dry_run=options.dry_run,
            prerelease=options.prerelease,
            fail_fast=options.fail_fast,
            hooks=HookManager(project, options.skip),
        )

    @staticmethod
    def do_add(
        project: Project,
        *,
        selection: GroupSelection,
        sync: bool = True,
        no_save: bool = False,
        save: str = "compatible",
        strategy: str = "reuse",
        editables: Collection[str] = (),
        packages: Collection[str] = (),
        unconstrained: bool = False,
        no_editable: bool = False,
        no_self: bool = False,
        dry_run: bool = False,
        prerelease: bool | None = None,
        fail_fast: bool = False,
        hooks: HookManager | None = None,
    ) -> None:
        """Add packages and install"""
        from pdm.cli.actions import do_lock, do_sync
        from pdm.cli.utils import check_project_file, save_version_specifiers
        from pdm.models.requirements import parse_requirement
        from pdm.models.specifiers import get_specifier
        from pdm.utils import is_path_relative_to, normalize_name

        hooks = hooks or HookManager(project)
        check_project_file(project)
        if no_save and not sync:
            raise PdmUsageError("Cannot use --no-save with --no-sync.")
        if no_save and not (packages or editables):
            raise PdmUsageError("--no-save requires at least one package.")
        if editables and no_editable:
            raise PdmUsageError("Cannot use --no-editable with editable packages given.")
        group = selection.one()
        # The lockfile and the resolved dependencies are keyed by the normalized group name,
        # while pyproject.toml keeps the name as given.
        normalized_group = normalize_name(group)
        tracked_names: set[str] = set()
        requirements: list[Requirement] = []
        lock_groups = ["default"] if project.lockfile.empty() else project.lockfile.groups
        if lock_groups is not None and normalized_group not in lock_groups:
            if project.enable_write_lockfile and not no_save:
                project.core.ui.info(f"Adding group [success]{group}[/] to lockfile")
            lock_groups.append(normalized_group)
        if (
            group == "default" or (not selection.dev and normalized_group not in project.pyproject.dev_dependencies)
        ) and editables:
            raise PdmUsageError("Cannot add editables to the default or optional dependency group")
        for r in [parse_requirement(line, True) for line in editables] + [parse_requirement(line) for line in packages]:
            if project.is_distribution and normalize_name(name := project.name) == r.key and not r.extras:
                project.core.ui.warn(f"Package [req]{name}[/] is the project itself.")
                continue
            if (
                not no_save
                and r.is_file_or_url
                and r.is_local_dir  # type: ignore[attr-defined]
                and not (
                    r.path is not None  # type: ignore[attr-defined]
                    and not r.path.is_absolute()  # type: ignore[attr-defined]
                    and r.path.parts[:1] == ("..",)  # type: ignore[attr-defined]
                )
                and is_path_relative_to(r.absolute_path, project.root)  # type: ignore[attr-defined]
            ):
                project.add_member(r.absolute_path, dry_run=dry_run)  # type: ignore[attr-defined]
            if r.is_file_or_url:
                r.relocate(project.backend)  # type: ignore[attr-defined]
            key = r.identify()
            tracked_names.add(key)
            requirements.append(r)
        try:
            if requirements and no_save:
                project.core.ui.echo(
                    "Installing without saving: " + ", ".join(f"[req]{r.as_line()}[/]" for r in requirements)
                )
            elif requirements:
                project.core.ui.echo(
                    f"Adding {'[bold]global[/] ' if project.is_global else ''}packages to [primary]{group}[/] "
                    f"{'dev-' if selection.dev else ''}dependencies: "
                    + ", ".join(f"[req]{r.as_line()}[/]" for r in requirements)
                )
            project.add_dependencies(requirements, group, selection.dev or False, write=False)
            all_dependencies = project.all_dependencies
            group_deps = all_dependencies[normalized_group]
            for req in group_deps:
                if req.identify() in tracked_names:
                    req.prerelease = prerelease
            if unconstrained:
                if not requirements:
                    raise PdmUsageError("--unconstrained requires at least one package")
                for req in group_deps:
                    req.specifier = get_specifier("")

            if not sync and not project.enable_write_lockfile:
                if not dry_run:
                    project.add_dependencies(requirements, group, selection.dev or False)
                return

            reqs = [r for g, deps in all_dependencies.items() for r in deps if lock_groups is None or g in lock_groups]
            with hooks.skipping("post_lock"):
                resolved = do_lock(
                    project,
                    strategy,
                    tracked_names,
                    reqs,
                    dry_run=True,
                    hooks=hooks,
                    groups=lock_groups,
                )

            if not no_save:
                # Update dependency specifiers and lockfile hash.
                deps_to_update = group_deps if unconstrained else requirements
                save_version_specifiers(deps_to_update, resolved, save)
                if not dry_run:
                    project.add_dependencies(deps_to_update, group, selection.dev or False)
                    project.write_lockfile(show_message=False)
            hooks.try_emit("post_lock", resolution=resolved, dry_run=dry_run or no_save)
            if sync:
                do_sync(
                    project,
                    selection=GroupSelection(project, groups=[group], default=False),
                    no_editable=no_editable and tracked_names,
                    no_self=no_self or no_save or group != "default",
                    requirements=list(group_deps),
                    dry_run=dry_run,
                    fail_fast=fail_fast,
                    hooks=hooks,
                )
        finally:
            if no_save:
                project.pyproject.reload()
                project.lockfile.reload()
