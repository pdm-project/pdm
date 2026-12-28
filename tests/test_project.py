from __future__ import annotations

import os
import sys
import venv
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pbs_installer import PythonVersion
from pytest_httpserver import HTTPServer

from pdm.compat import tomllib
from pdm.environments import PythonEnvironment
from pdm.exceptions import PDMDeprecationWarning, PdmException, PdmUsageError, ProjectError
from pdm.models.requirements import parse_requirement
from pdm.models.specifiers import PySpecSet
from pdm.models.venv import get_venv_python
from pdm.project.interpreters import remember_python
from pdm.project.lockfile import PDMLock, PyLock
from pdm.project.project_file import PyProject
from pdm.utils import atomic_open_for_write, cd, is_path_relative_to, parse_version

if TYPE_CHECKING:
    from pdm.project.core import Project
    from pdm.pytest import PDMCallable

PYTHON_VERSIONS = ["3.9.7", "3.10.12", "3.10.11", "3.9.0", "3.10.13", "3.9.12"]


@pytest.mark.parametrize(
    ("file_class", "filename"),
    [
        (PyProject, "pyproject.toml"),
        (PDMLock, "pdm.lock"),
        (PyLock, "pylock.toml"),
    ],
)
def test_project_toml_files_are_written_atomically(tmp_path, core, mocker, file_class, filename):
    target = tmp_path / filename
    toml_file = file_class(target, ui=core.ui)
    toml_file.set_data({"test": {"value": "data"}})
    atomic_write = mocker.patch(
        "pdm.project.toml_file.atomic_open_for_write",
        wraps=atomic_open_for_write,
    )

    toml_file.write(show_message=False)

    atomic_write.assert_called_once_with(target, encoding="utf-8", newline="")
    with target.open("rb") as fp:
        assert tomllib.load(fp) == {"test": {"value": "data"}}


def test_atomic_toml_write_preserves_line_endings(tmp_path, core):
    target = tmp_path / "pyproject.toml"
    target.write_bytes(b'[project]\r\nname = "demo"\r\nversion = "0.1.0"\r\n')
    pyproject = PyProject(target, ui=core.ui)
    pyproject.open_for_write()["project"]["description"] = "Demo project"

    pyproject.write(show_message=False)

    content = target.read_bytes()
    assert b"\r\n" in content
    assert b"\n" not in content.replace(b"\r\n", b"")


def test_pyproject_write_without_open_for_write(tmp_path, core):
    target = tmp_path / "pyproject.toml"
    target.write_text('[project]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    pyproject = PyProject(target, ui=core.ui)
    pyproject.metadata["version"] = "0.2.0"

    with pytest.warns(PDMDeprecationWarning, match="without calling open_for_write"):
        pyproject.write(show_message=False)

    with target.open("rb") as fp:
        assert tomllib.load(fp)["project"] == {"name": "demo", "version": "0.2.0"}


def get_python_versions() -> list[PythonVersion]:
    python_versions = []
    for v in PYTHON_VERSIONS:
        major, minor, micro = v.split(".")
        python_versions.append(PythonVersion("cpython", int(major), int(minor), int(micro)))
    return python_versions


def test_project_python_with_pyenv_support(project, mocker, monkeypatch):
    project._saved_python = None
    project._python = None
    monkeypatch.setenv("PDM_IGNORE_SAVED_PYTHON", "1")
    mocker.patch("pdm.project.core.PYENV_ROOT", str(project.root))
    pyenv_python = project.root / "shims/python"
    if os.name == "nt":
        pyenv_python = pyenv_python.with_suffix(".bat")
    pyenv_python.parent.mkdir()
    pyenv_python.touch()
    mocker.patch(
        "findpython.python.PythonVersion._get_version",
        return_value=parse_version("3.9.0"),
    )
    mocker.patch("findpython.python.PythonVersion._get_interpreter", return_value=sys.executable)
    assert Path(project.python.path) == pyenv_python
    assert project.python.executable == Path(sys.executable)

    # Clean cache
    project._python = None

    project.project_config["python.use_pyenv"] = False
    assert Path(project.python.path) != pyenv_python


def test_project_config_items(project):
    config = project.config

    for item in ("python.use_pyenv", "pypi.url", "cache_dir"):
        assert item in config


def test_project_config_set_invalid_key(project):
    config = project.project_config

    with pytest.raises(KeyError):
        config["foo"] = "bar"


def test_workspace_member_detection(project, core):
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    member_project = core.create_project(member_path)

    assert [path.name for path in project.iter_members()] == ["foo"]
    assert project.has_member(member_path)
    assert member_project.workspace_project is not None
    assert member_project.workspace_project.root == project.root
    assert member_project.lockfile._path == project.root / "pdm.lock"
    assert member_project.environment.project.root == project.root
    assert member_project.environment.packages_path == project.environment.packages_path


def test_workspace_root_adds_members_as_implicit_editable_dependencies(project):
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    dependencies = project.get_dependencies("default")

    member_dependency = dependencies[-1]
    assert member_dependency.name == "foo"
    assert member_dependency.editable
    assert member_dependency.str_path == "./packages/foo"


def test_workspace_root_reached_through_a_relative_path(project, core):
    """`pdm -p ../<workspace>` must still resolve the members' relative paths."""
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    sibling = project.root.parent / "elsewhere"
    sibling.mkdir(exist_ok=True)
    # Project.root is only made absolute, so a `..` survives into it.
    indirect = core.create_project(sibling / ".." / project.root.name)

    dependencies = indirect.get_dependencies("default")

    member_dependency = dependencies[-1]
    assert member_dependency.name == "foo"
    assert member_dependency.editable
    assert member_dependency.str_path == "./packages/foo"


def test_workspace_member_declared_in_dev_group_not_forced_into_default(project, pdm):
    """Workspace members already in other groups must not be re-added to default (#3816)."""
    project.pyproject.settings["workspace"] = {"members": ["packages/*"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    # Declare the member only in a dev/test group, not in main dependencies.
    project.add_dependencies(
        [parse_requirement("foo @ file:///${PROJECT_ROOT}/packages/foo", True)],
        "test",
        True,
    )

    all_deps = project._resolve_dependencies()
    default_deps = project.get_dependencies("default", all_deps)
    assert all(getattr(dep, "name", None) != "foo" for dep in default_deps)

    test_deps = project.get_dependencies("test", all_deps)
    assert any(getattr(dep, "name", None) == "foo" for dep in test_deps)

    pdm(["lock"], obj=project, strict=True)
    assert project.get_locked_repository().candidates["foo"].req.groups == ["test"]


def test_add_member_to_workspace(project):
    project.pyproject.settings["workspace"] = {"members": []}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    project.add_member(member_path, show_message=False)
    project.add_member(member_path, show_message=False)
    project.pyproject.reload()

    assert project.pyproject.settings["workspace"]["members"] == ["packages/foo"]


def test_add_member_from_workspace_member_updates_root(project, core):
    project.pyproject.settings["workspace"] = {"members": ["packages/foo"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    new_member_path = project.root / "packages" / "bar"
    new_member_path.mkdir(parents=True)
    new_member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "bar"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    member_project = core.create_project(member_path)

    member_project.add_member(new_member_path, show_message=False)

    project.pyproject.reload()
    assert project.pyproject.settings["workspace"]["members"] == ["packages/foo", "packages/bar"]


def test_remove_member_from_workspace_member_updates_root(project, core):
    project.pyproject.settings["workspace"] = {"members": ["packages/foo", "packages/bar", "packages/*"]}
    project.pyproject.write()
    member_path = project.root / "packages" / "foo"
    member_path.mkdir(parents=True)
    member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "foo"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    removed_member_path = project.root / "packages" / "bar"
    removed_member_path.mkdir(parents=True)
    removed_member_path.joinpath("pyproject.toml").write_text(
        '[project]\nname = "bar"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    member_project = core.create_project(member_path)

    assert member_project.remove_member(removed_member_path, show_message=False)

    project.pyproject.reload()
    assert project.pyproject.settings["workspace"]["members"] == ["packages/foo", "packages/*"]


def test_project_sources_overriding_pypi(project):
    project.project_config["pypi.url"] = "https://test.pypi.org/simple"
    assert project.sources[0].url == "https://test.pypi.org/simple"

    project.pyproject.settings["source"] = [{"url": "https://example.org/simple", "name": "pypi", "verify_ssl": True}]
    assert project.sources[0].url == "https://example.org/simple"


@pytest.mark.parametrize("origin", ["pyproject.toml", "pdm.toml", "named"])
@pytest.mark.parametrize("url", ["https://user:${TOKEN}@example.org/simple", "https://example.org/${TOKEN}"])
def test_project_source_rejects_env_vars(project, monkeypatch, origin, url):
    monkeypatch.delenv("PDM_PYPI_URL", raising=False)
    monkeypatch.setenv("TOKEN", "private-value")
    project.global_config["pypi.url"] = url
    if origin == "pyproject.toml":
        project.pyproject.settings["source"] = [{"name": "pypi", "url": url}]
    elif origin == "named":
        project.project_config["pypi.pypi.url"] = url
    else:
        project.project_config["pypi.url"] = url
        with pytest.raises(PdmUsageError, match="global PDM configuration"):
            _ = project.default_source
    with pytest.raises(PdmUsageError, match="global PDM configuration") as exc:
        _ = project.sources
    assert "private-value" not in str(exc.value)


@pytest.mark.parametrize("origin", ["global", "environment", "named"])
def test_trusted_source_expands_env_vars(project, monkeypatch, origin):
    monkeypatch.delenv("PDM_PYPI_URL", raising=False)
    monkeypatch.setenv("TOKEN", "a+b/c")
    url = "https://user:${TOKEN}@example.org/simple"
    expected = "https://user:a%2Bb%2Fc@example.org/simple"
    name = "private" if origin == "named" else "pypi"
    if origin == "environment":
        monkeypatch.setenv("PDM_PYPI_URL", url)
    elif origin == "global":
        project.global_config["pypi.url"] = url
    else:
        project.global_config["pypi.private.url"] = url
    project.pyproject.settings["source"] = [{"name": name}]
    assert project.get_sources()[0].url == expected
    assert project.get_sources(expand_env=False)[0].url == url
    if name == "pypi":
        assert project.default_source.url == expected


def test_project_url_cannot_use_env_url_trust(project, monkeypatch):
    monkeypatch.setenv("PDM_PYPI_URL", "https://example.org/simple")
    project.pyproject.settings["source"] = [{"name": "pypi", "url": "https://${TOKEN}@example.org/simple"}]
    with pytest.raises(PdmUsageError, match="global PDM configuration"):
        _ = project.sources


def test_project_source_allows_only_local_project_root(project, monkeypatch):
    monkeypatch.setenv("PROJECT_ROOT", "ignored")
    source = {"name": "local", "type": "find_links", "url": "file:///${PROJECT_ROOT}/packages"}
    project.pyproject.settings["source"] = [source]
    assert project.get_sources()[0].url == project.root.as_uri() + "/packages"
    assert project.get_sources(expand_env=False)[0].url == source["url"]
    for url in ("https://example.org/${PROJECT_ROOT}", "file:///${PROJECT_ROOT}/${TOKEN}"):
        project.pyproject.settings["source"][0]["url"] = url
        with pytest.raises(PdmUsageError, match="global PDM configuration"):
            project.get_sources()


def test_uv_commands_reject_project_source_templates(project):
    from pdm.installers.uv import UvSynchronizer
    from pdm.resolver.uv import UvResolver

    project.core.__dict__["uv_cmd"] = ["uv"]
    resolver = UvResolver(
        project.environment, requirements=[], target=project.environment.spec, update_strategy="all", strategies=set()
    )
    synchronizer = UvSynchronizer(project.environment)
    project.pyproject.settings["source"] = [{"name": "private", "url": "https://${TOKEN}@example.org/simple"}]
    for command in (resolver._build_lock_command, synchronizer._get_sync_command):
        with pytest.raises(PdmUsageError, match="global PDM configuration"):
            command()


def test_global_project(tmp_path, core):
    project = core.create_project(tmp_path, True)
    assert project.is_global
    assert isinstance(project.environment, PythonEnvironment)


def test_auto_global_project(tmp_path, core):
    tmp_path.joinpath(".pdm-home").mkdir()
    (tmp_path / ".pdm-home/config.toml").write_text("[global_project]\nfallback = true\n")
    with cd(tmp_path):
        project = core.create_project(global_config=tmp_path / ".pdm-home/config.toml")
    assert project.is_global


def test_project_use_venv(project):
    project._saved_python = None
    project._python = None
    scripts = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    venv.create(project.root / "venv", symlinks=True)
    remember_python(project.root, get_venv_python(project.root / "venv"))

    project.project_config["python.use_venv"] = True
    env = project.environment
    assert env.interpreter.executable == project.root / "venv" / scripts / f"python{suffix}"
    assert not env.is_local


def test_project_packages_path(project):
    packages_path = project.environment.packages_path
    version = ".".join(map(str, sys.version_info[:2]))
    if os.name == "nt" and sys.maxsize <= 2**32:
        assert packages_path.name == version + "-32"
    else:
        assert packages_path.name == version


def test_project_auto_detect_copied_venv(project, mocker):
    root = project.root / ".venv"
    venv.create(root, symlinks=False)
    python = get_venv_python(root)
    project.project_config["python.use_venv"] = True
    project._saved_python = python.as_posix()

    # Some Python distributions require shared libraries next to the executable.
    # Test selection independently of whether this host can start a copied binary.
    mocker.patch("pdm.models.python.PythonInfo.valid", True)
    mocker.patch("pdm.models.python.PythonInfo.version", parse_version("3.11"))
    assert project.resolve_interpreter().path == python
    project._saved_python = None
    assert project.resolve_interpreter().path == python


@pytest.mark.parametrize("path", ["python", "./bin/python", "../python", "~/.venv/bin/python", ""])
def test_saved_python_ignores_non_absolute_paths(project, path):
    (project.root / ".pdm-python").write_text(path, encoding="utf-8")
    assert project._saved_python is None


def test_saved_python_requires_local_approval(project, monkeypatch):
    path = project.root / "python"
    path.touch()
    (project.root / ".pdm-python").write_text(f"{path}\n", encoding="utf-8")
    assert project._saved_python is None
    project._saved_python = path.as_posix()
    assert project._saved_python == path.as_posix()

    monkeypatch.setenv("PDM_PYTHON", "custom-python")
    assert project._saved_python == "custom-python"


def test_interpreter_approval_is_local_to_project(project, monkeypatch):
    path = project._saved_python
    assert path
    other = project.root / "another"
    other.mkdir()
    (other / ".pdm-python").write_text(path)
    assert project.core.create_project(other, global_config=project.global_config.config_file)._saved_python is None

    # Project files must never serve as the local approval store.
    state = project.root / "state"
    monkeypatch.setattr("pdm.project.interpreters.TRUST_ROOT", state)
    project._saved_python = path
    assert not state.exists()
    assert project._saved_python is None


@pytest.mark.parametrize("dirname", [".venv", "venv", "env"])
@pytest.mark.parametrize("symlink", [False, True])
def test_unapproved_venv_is_never_probed(project, mocker, dirname, symlink):
    from pdm.cli.commands.venv.utils import VenvProvider

    project.project_config["python.use_venv"] = True
    project._saved_python = None
    root = project.root / dirname
    python = get_venv_python(root)
    python.parent.mkdir(parents=True)
    (root / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n")
    if symlink:
        try:
            python.symlink_to(sys.executable)
        except OSError as e:
            pytest.skip(f"symlink is not supported: {e}")
    else:
        python.touch()
    probe = mocker.patch("pdm.models.python.PythonInfo.from_path", side_effect=AssertionError("unexpected probe"))
    create = mocker.patch.object(project, "_create_virtualenv", side_effect=ProjectError("no trusted venv"))

    with pytest.raises(ProjectError, match="no trusted venv"):
        project.resolve_interpreter()
    create.assert_called_once()
    probe.assert_not_called()
    assert list(VenvProvider(project).find_pythons()) == []
    assert project._saved_python is None


@pytest.mark.parametrize("value", ["python", "alias", "sub/../python", "/proc/self/cwd/python", "//host/share/python"])
def test_unapproved_saved_python_is_never_probed(project, mocker, value):
    from pdm.models.python import PythonInfo

    (project.root / "python").touch()
    (project.root / "sub").mkdir()
    if value == "alias":
        try:
            (project.root / value).symlink_to(sys.executable)
        except OSError as e:
            pytest.skip(f"symlink is not supported: {e}")
    (project.root / ".pdm-python").write_text(str(project.root / value))
    fallback = PythonInfo.from_path(sys.executable)
    mocker.patch.object(project, "iter_interpreters", return_value=[fallback])
    probe = mocker.patch.object(PythonInfo, "from_path", side_effect=AssertionError("unexpected probe"))

    assert project.resolve_interpreter() is fallback
    probe.assert_not_called()


def test_explicit_venv_selection_survives_restart(project, pdm):
    root = project.root / ".venv"
    venv.create(root, symlinks=True)
    python = get_venv_python(root)
    project.project_config["python.use_venv"] = True
    pdm(["use", "--venv", "in-project"], obj=project, strict=True)

    reopened = project.core.create_project(project.root, global_config=project.global_config.config_file)
    assert reopened._saved_python == python.as_posix()
    assert reopened.resolve_interpreter().path == python
    reopened._saved_python = None
    assert reopened.resolve_interpreter().path == python


@pytest.mark.parametrize("change", ["replace", "redirect", "config"])
def test_interpreter_approval_expires_on_change(project, change):
    from pdm.cli.commands.venv.utils import VenvProvider

    root = project.root / ".venv"
    python = get_venv_python(root)
    python.parent.mkdir(parents=True)
    python.touch()
    project._saved_python = python.as_posix()
    assert project._saved_python
    if change == "config":
        (root / "pyvenv.cfg").write_text("home = changed")
    elif change == "redirect":
        python.unlink()
        try:
            python.symlink_to(sys.executable)
        except OSError as e:
            pytest.skip(f"symlink is not supported: {e}")
    else:
        python.write_bytes(b"changed")
    assert project._saved_python is None
    assert list(VenvProvider(project).find_pythons()) == []


@pytest.mark.parametrize("symlink", [False, True])
def test_automatic_creation_preserves_existing_venv(project, symlink):
    project._saved_python = None
    project.project_config["python.use_venv"] = True
    root = project.root / ".venv"
    if symlink:
        try:
            root.symlink_to(project.root / "target", target_is_directory=True)
        except OSError as e:
            pytest.skip(f"symlink is not supported: {e}")
        (project.root / "target").mkdir()
    python = get_venv_python(root)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(b"original")

    with pytest.raises(ProjectError, match="pdm use"):
        project.resolve_interpreter()
    assert root.is_symlink() is symlink
    assert python.read_bytes() == b"original"


@pytest.mark.path
def test_ignore_saved_python(project, monkeypatch):
    project.project_config["python.use_venv"] = True
    project._python = None
    scripts = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    venv.create(project.root / "venv", symlinks=True)
    remember_python(project.root, get_venv_python(project.root / "venv"))
    saved = Path(project._saved_python)
    monkeypatch.setenv("PDM_IGNORE_SAVED_PYTHON", "1")
    assert project.python.executable != saved
    assert project.python.executable == project.root / "venv" / scripts / f"python{suffix}"


def test_select_dependencies(project):
    project.pyproject.metadata["dependencies"] = ["requests"]
    project.pyproject.metadata["optional-dependencies"] = {
        "security": ["cryptography"],
        "venv": ["virtualenv"],
    }
    project.pyproject.dependency_groups.update(
        {
            "test": ["pytest"],
            "doc": ["mkdocs"],
            "all": [{"include-group": "test"}, {"include-group": "doc"}],
        }
    )
    assert sorted([r.key for r in project.get_dependencies()]) == ["requests"]
    assert sorted([r.key for r in project.get_dependencies("security")]) == ["cryptography"]
    assert sorted([r.key for r in project.get_dependencies("test")]) == ["pytest"]
    assert sorted([r.key for r in project.get_dependencies("all")]) == ["mkdocs", "pytest"]
    assert sorted(project.iter_groups()) == [
        "all",
        "default",
        "doc",
        "security",
        "test",
        "venv",
    ]


def test_invalid_dependency_group(project):
    project.pyproject.dependency_groups.update(
        {
            "invalid": [{"invalid-key": True}],
            "missing": [{"include-group": "missing-group"}],
            "doc": ["mkdocs"],
            "recursive": [{"include-group": "invalid"}],
        }
    )
    assert sorted([r.key for r in project.get_dependencies("doc")]) == ["mkdocs"]
    with pytest.raises(ProjectError, match="Invalid dependency group item"):
        project.get_dependencies("invalid")
    with pytest.raises(ProjectError, match="Invalid dependency group item"):
        project.get_dependencies("recursive")
    with pytest.raises(ProjectError, match="Missing group 'missing-group'"):
        project.get_dependencies("missing")


def test_dev_dependencies_merge_does_not_modify_dependency_groups(tmp_path, core):
    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
        '[dependency-groups]\ntest = ["pytest"]\n\n'
        '[tool.pdm.dev-dependencies]\ntest = ["coverage"]\n'
    )
    pyproject = PyProject(pyproject_file, ui=core.ui)
    content_hash = pyproject.content_hash()

    assert pyproject.dev_dependencies == {"test": ["pytest", "coverage"]}
    assert pyproject.dev_dependencies == {"test": ["pytest", "coverage"]}
    assert pyproject.dependency_groups == {"test": ["pytest"]}
    assert pyproject.content_hash() == content_hash


@pytest.mark.path
def test_set_non_exist_python_path(project_no_init):
    project_no_init._saved_python = (project_no_init.root / "non-exist-python").as_posix()
    project_no_init._python = None
    assert project_no_init.python.executable.name != "non-exist-python"


@pytest.mark.usefixtures("venv_backends")
def test_create_venv_first_time(pdm, project, local_finder):
    project.project_config.update({"venv.in_project": False})
    project._saved_python = None
    result = pdm(["install"], obj=project)
    assert result.exit_code == 0
    venv_parent = project.root / "venvs"
    venv_path = next(venv_parent.iterdir(), None)
    assert venv_path is not None

    assert Path(project._saved_python).relative_to(venv_path)


@pytest.mark.usefixtures("venv_backends", "local_finder")
@pytest.mark.parametrize("with_pip", [True, False])
def test_create_venv_in_project(pdm, project, with_pip):
    project.project_config.update({"venv.in_project": True, "venv.with_pip": with_pip})
    project._saved_python = None
    result = pdm(["install"], obj=project)
    assert result.exit_code == 0
    assert project.root.joinpath(".venv").exists()
    working_set = project.environment.get_working_set()
    assert ("pip" in working_set) is with_pip


@pytest.mark.usefixtures("venv_backends")
def test_find_interpreters_from_venv(pdm, project, local_finder):
    project.project_config.update({"venv.in_project": False})
    project._saved_python = None
    result = pdm(["install"], obj=project)
    assert result.exit_code == 0
    venv_parent = project.root / "venvs"
    venv_path = next(venv_parent.iterdir(), None)
    venv_python = get_venv_python(venv_path)

    assert any(venv_python == p.executable for p in project.find_interpreters())


@pytest.mark.usefixtures("local_finder")
def test_find_interpreters_without_duplicate_relative_paths(pdm, project):
    project._saved_python = None
    venv.create(project.root / ".venv", clear=True)
    with cd(project.root):
        bin_dir = "Scripts" if os.name == "nt" else "bin"
        suffix = ".exe" if os.name == "nt" else ""
        found = list(project.find_interpreters(f".venv/{bin_dir}/python{suffix}"))
        assert len(found) == 1


def test_iter_project_venvs(project):
    from pdm.cli.commands.venv.utils import get_venv_prefix, iter_venvs
    from pdm.models.venv import get_venv_python

    venv_parent = Path(project.config["venv.location"])
    venv_prefix = get_venv_prefix(project)
    for name in ("foo", "bar", "baz"):
        venv_python = get_venv_python(venv_parent / (venv_prefix + name))
        venv_python.parent.mkdir(parents=True)
        venv_python.touch()
    dot_venv_python = get_venv_python(project.root / ".venv")
    dot_venv_python.parent.mkdir(parents=True)
    dot_venv_python.touch()
    venv_keys = [key for key, _ in iter_venvs(project)]
    assert sorted(venv_keys) == ["bar", "baz", "foo", "in-project"]


def test_load_extra_sources(project):
    project.pyproject.settings["source"] = [
        {
            "name": "custom",
            "url": "https://custom.pypi.org/simple",
        }
    ]
    project.global_config["pypi.extra.url"] = "https://extra.pypi.org/simple"
    sources = project.sources
    assert len(sources) == 3
    assert [item.name for item in sources] == ["pypi", "custom", "extra"]

    project.global_config["pypi.ignore_stored_index"] = True
    sources = project.sources
    assert len(sources) == 1
    assert [item.name for item in sources] == ["custom"]


def test_no_index_raise_error(project):
    project.global_config["pypi.ignore_stored_index"] = True
    with pytest.raises(PdmException, match="You must specify at least one index"), project.environment.get_finder():
        pass


def test_access_index_with_auth(project, httpserver: HTTPServer):
    httpserver.expect_request(
        "/simple/my-package", method="GET", headers={"Authorization": "Basic Zm9vOmJhcg=="}
    ).respond_with_data("OK")
    project.global_config.update(
        {
            "pypi.extra.url": httpserver.url_for("/simple"),
            "pypi.extra.username": "foo",
            "pypi.extra.password": "bar",
        }
    )
    session = project.environment.session
    resp = session.get(httpserver.url_for("/simple/my-package"))
    assert resp.is_success


def test_configured_source_overwriting(project):
    project.pyproject.settings["source"] = [
        {
            "name": "custom",
            "url": "https://custom.pypi.org/simple",
        }
    ]
    project.global_config["pypi.custom.url"] = "https://extra.pypi.org/simple"
    project.global_config["pypi.custom.verify_ssl"] = False
    project.project_config["pypi.custom.username"] = "foo"
    project.project_config["pypi.custom.password"] = "bar"
    sources = project.sources
    assert [source.name for source in sources] == ["pypi", "custom"]
    custom_source = sources[1]
    assert custom_source.url == "https://custom.pypi.org/simple"
    assert custom_source.verify_ssl is False
    assert custom_source.username == "foo"
    assert custom_source.password == "bar"


def test_invoke_pdm_adding_configured_args(project, pdm, mocker, core):
    project.pyproject.settings["options"] = {
        "install": ["--no-self", "--no-editable"],
        "add": ["--no-isolation"],
        "lock": ["--platform=linux"],
    }
    project.pyproject.write()
    mocker.patch.object(core, "handle")
    parser = mocker.spy(core.parser, "parse_args")
    pdm(["add", "requests"], obj=project)
    parser.assert_called_with(["add", "--no-isolation", "requests"])
    pdm(["install", "--check"], obj=project)
    parser.assert_called_with(["install", "--no-self", "--no-editable", "--check"])
    pdm(["lock", "--lockfile", "pdm.2.lock"], obj=project)
    parser.assert_called_with(["lock", "--platform=linux", "--lockfile", "pdm.2.lock"])
    pdm(["-c", "/dev/null", "lock"], obj=project)
    parser.assert_called_with(["-c", "/dev/null", "lock", "--platform=linux"])
    pdm(["--conf", "install", "install"], obj=project)
    parser.assert_called_with(["--conf", "install", "install", "--no-self", "--no-editable"])
    pdm(["--verbose", "add", "requests"], obj=project)
    parser.assert_called_with(["--verbose", "add", "--no-isolation", "requests"])


def test_invoke_pdm_options_loaded_from_target_project(project, pdm, mocker, tmp_path):
    """Regression test for https://github.com/pdm-project/pdm/issues/3756.

    When -p/--project is used, [tool.pdm.options] must be read from the
    target project, not from the current working directory.
    """

    # Set options on the current (cwd) project — these must NOT be applied.
    project.pyproject.settings["options"] = {"install": ["--no-editable"]}
    project.pyproject.write()

    # Build a second project at a tmp location with different options.
    target_root = tmp_path / "target_project"
    target_root.mkdir()
    pyproject = target_root / "pyproject.toml"
    pyproject.write_text("[tool.pdm.options]\ninstall = ['--no-self']\n")

    handle = mocker.patch("pdm.core.Core.handle")
    # Invoke WITHOUT obj= so the real project-path resolution path is exercised.
    pdm(["install", "-p", str(target_root)])
    # Should use --no-self from target_project, NOT --no-editable from cwd project.
    args_used = handle.call_args[0][-1]
    assert args_used.no_self, "Expected --no-self in args"
    assert not args_used.no_editable, "Did not expect --no-editable in args"


@pytest.fixture()
def prepare_repository(repository, project):
    repository.add_candidate("foo", "3.0", ">=3.8,<3.13")
    repository.add_candidate("foo", "2.0", ">=3.7,<3.12")
    repository.add_candidate("foo", "1.0", ">=3.7")
    project.environment.python_requires = PySpecSet(">=3.9")
    project.add_dependencies(["foo"])


@pytest.mark.usefixtures("prepare_repository")
@pytest.mark.parametrize("is_quiet,extra_args", [(True, ("-q",)), (False, ())])
def test_quiet_mode(pdm, project, is_quiet, extra_args, recwarn):
    result = pdm(["lock", *extra_args], obj=project)

    assert result.exit_code == 0
    assert len(recwarn) > 0

    assert 'For example, "<3.13,>=3.9"' in str(recwarn[0].message)
    assert 'For example, "<3.12,>=3.9"' in str(recwarn[1].message)
    assert ("to suppress these warnings" in result.stderr) is not is_quiet
    assert project.get_locked_repository().candidates["foo"].version == "1.0"


@pytest.mark.usefixtures("prepare_repository")
@pytest.mark.parametrize("pattern,suppressed", [("foo", True), ("bar", False), ("*", True), ("f?o", True)])
def test_ignore_package_warning(pdm, project, recwarn, pattern, suppressed):
    project.pyproject.settings["ignore_package_warnings"] = [pattern]
    result = pdm(["lock"], obj=project)

    assert result.exit_code == 0
    assert (len(recwarn) == 0) is suppressed


def test_filter_sources_with_config(project):
    project.pyproject.settings["source"] = [
        {"name": "source1", "url": "https://source1.org/simple", "include_packages": ["foo", "foo-*"]},
        {
            "name": "source2",
            "url": "https://source2.org/simple",
            "include_packages": ["foo-bar", "bar*"],
            "exclude_packages": ["baz-*"],
        },
        {"name": "pypi", "url": "https://pypi.org/simple"},
    ]
    repository = project.get_repository()

    def expect_sources(requirement: str, expected: list[str]) -> None:
        sources = repository.get_filtered_sources(parse_requirement(requirement))
        assert sorted([source.name for source in sources]) == sorted(expected)

    expect_sources("foo", ["source1"])
    expect_sources("foo-baz", ["source1"])
    expect_sources("foo-bar", ["source1", "source2"])
    expect_sources("bar-extra", ["source2"])
    expect_sources("baz-extra", ["source1", "pypi"])


@pytest.mark.parametrize("use_venv", [pytest.param(True, marks=pytest.mark.network), False])
def test_find_interpreters_with_PDM_IGNORE_ACTIVE_VENV(
    pdm: PDMCallable,
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    use_venv: bool,
):
    project._saved_python = None
    project._python = None
    project.project_config["python.use_venv"] = use_venv
    venv.create(venv_path := project.root / "venv", symlinks=True)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv_path))
    monkeypatch.setenv("PDM_IGNORE_ACTIVE_VENV", "1")

    venv_python = get_venv_python(venv_path)
    pythons = list(project.find_interpreters())

    assert pythons, "PDM should find interpreters with PDM_IGNORE_ACTIVE_VENV"
    # Test requires that some interpreters are available outside the venv
    assert any(venv_python != p.executable for p in project.find_interpreters())
    # No need to assert, exception raised if not found
    interpreter = project.resolve_interpreter()
    assert interpreter.executable != venv_python

    if use_venv:
        project.project_config["venv.in_project"] = True
        pdm("install", strict=True, obj=project)
        assert project._saved_python
        python = Path(project._saved_python)
        assert is_path_relative_to(python, project.root)
        assert not is_path_relative_to(python, venv_path)


@pytest.mark.parametrize(
    "var,key,settings,expected",
    [
        ("PDM_VAR", "var", {}, "from-env"),
        ("pdm_var", "var", {}, "from-env"),
        ("PDM_NOPE", "var", {"var": "from-settings"}, "from-settings"),
        ("PDM_VAR", "var", {"var": "from-settings"}, "from-env"),
        ("PDM_NOPE", "nested.var", {"nested": {"var": "from-settings"}}, "from-settings"),
        ("PDM_NOPE", "noop", {}, None),
    ],
)
def test_env_or_setting(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    var: str,
    key: str,
    settings: dict,
    expected: str | None,
):
    monkeypatch.setenv("PDM_VAR", "from-env")
    project.pyproject.settings.update(settings)

    assert project.env_or_setting(var, key) == expected


@pytest.mark.parametrize(
    "var,setting,expected",
    [
        (None, None, []),
        ("", None, []),
        (" ", None, []),
        (None, "", []),
        (None, " ", []),
        (None, [], []),
        ("var", None, ["var"]),
        ("val1,val2", None, ["val1", "val2"]),
        ("val1, val2", None, ["val1", "val2"]),
        ("val1, , , val2", None, ["val1", "val2"]),
        (None, "val1,val2", ["val1", "val2"]),
        (None, ["val1", "val2"], ["val1", "val2"]),
        (None, [" val1", "val2 "], ["val1", "val2"]),
        (None, [" val1", "", "val2 ", " "], ["val1", "val2"]),
        (None, ["val1,val2", "val3,val4"], ["val1,val2", "val3,val4"]),
        ("val1,val2", ["val3", "val4"], ["val1", "val2"]),
    ],
)
def test_env_setting_list(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    var: str | None,
    setting: str | list[str] | None,
    expected: list[str],
):
    if var is not None:
        monkeypatch.setenv("PDM_VAR", var)
    if setting is not None:
        project.pyproject.settings["var"] = setting

    assert project.environment._setting_list("PDM_VAR", "var") == expected


def test_project_best_match_max(project, mocker):
    expected = PythonVersion("cpython", 3, 10, 13)
    mocker.patch(
        "pdm.project.core.get_all_installable_python_versions",
        return_value=get_python_versions(),
    )
    assert project.get_best_matching_cpython_version() == expected


def test_project_best_match_min(project, mocker):
    expected = PythonVersion("cpython", 3, 9, 0)
    mocker.patch(
        "pdm.project.core.get_all_installable_python_versions",
        return_value=get_python_versions(),
    )
    assert project.get_best_matching_cpython_version(use_minimum=True) == expected


def test_default_lockfile_format(project):
    assert project.lockfile._path.name == "pdm.lock"
    project.project_config["lock.format"] = "pylock"
    project._lockfile = None
    assert project.lockfile._path.name == "pylock.toml"

    with pytest.raises(ValueError):
        project.project_config["lock.format"] = "invalid"


def test_select_lockfile_format(project, pdm, capsys):
    pdm(["lock"], obj=project, strict=True)

    assert project.lockfile._path.name == "pdm.lock"
    project.project_config["lock.format"] = "pylock"
    project._lockfile = None
    capsys.readouterr()
    assert project.lockfile._path.name == "pdm.lock"
    _, err = capsys.readouterr()
    assert "`lock.format` is set to pylock but pylock.toml is not found" in err

    with cd(project.root):
        pdm(["export", "-f", "pylock", "-o", "pylock.toml"], strict=True)
    project._lockfile = None
    assert project.lockfile._path.name == "pylock.toml"


def test_saved_python_refuses_symlinked_pdm_python(project):
    real = project.root / "real-state.txt"
    real.write_text("untouched")
    link = project.root / ".pdm-python"
    link.unlink(missing_ok=True)
    try:
        link.symlink_to(real)
    except OSError as e:
        pytest.skip(f"symlink is not supported: {e}")

    with pytest.raises(PdmUsageError, match="symlink"):
        project._saved_python = "/some/python"

    # The symlink target outside .pdm-python is left untouched.
    assert real.read_text() == "untouched"
    assert link.is_symlink()


@pytest.mark.parametrize("name", ["pypi", "private"])
@pytest.mark.parametrize(
    "stored_url", [None, "https://example.org/other", "http://example.org/simple", "https://example.org/simple"]
)
def test_project_source_credentials_require_matching_url(project, mocker, name, stored_url):
    url = "https://example.org/simple"
    prefix = "pypi" if name == "pypi" else f"pypi.{name}"
    project.pyproject.settings["source"] = [{"name": name, "url": url}]
    if stored_url:
        project.global_config[f"{prefix}.url"] = stored_url
    project.global_config[f"{prefix}.username"] = "user"
    lookup = mocker.patch("pdm.models.auth.keyring.get_auth_info", return_value=("user", "secret"))

    (source,) = project.get_sources()
    if stored_url == url:
        assert source.url_with_credentials.secret == "https://user:secret@example.org/simple"
        lookup.assert_called_once_with(f"pdm-pypi-{name}", "user")
    else:
        assert source.url_with_credentials.secret == url
        assert source.username is None
        lookup.assert_not_called()


@pytest.mark.parametrize("name", ["pypi", "private"])
def test_local_index_override_does_not_inherit_global_password(project, mocker, name):
    prefix = "pypi" if name == "pypi" else f"pypi.{name}"
    mocker.patch("pdm.models.auth.keyring.save_auth_info", return_value=False)
    project.global_config[f"{prefix}.url"] = "https://example.org/simple"
    project.global_config[f"{prefix}.username"] = "user"
    project.global_config[f"{prefix}.password"] = "secret"
    project.project_config[f"{prefix}.url"] = "https://other.org/simple"

    source = next(source for source in project.sources if source.name == name)
    assert source.username is source.password is None
    if name == "pypi":
        assert project.default_source.password is None


def test_project_source_without_global_index_skips_keyring(project, mocker):
    project.pyproject.settings["source"] = [{"name": "private", "url": "https://example.org/simple"}]
    lookup = mocker.patch("pdm.models.auth.keyring.get_auth_info", return_value=("user", "secret"))
    (source,) = project.get_sources()
    source.populate_keyring_auth()
    lookup.assert_not_called()


def test_project_source_override_sends_no_global_auth(project, httpserver: HTTPServer, mocker):
    mocker.patch("pdm.models.auth.keyring.save_auth_info", return_value=False)
    project.global_config.update(
        {"pypi.extra.url": httpserver.url_for("/private"), "pypi.extra.username": "foo", "pypi.extra.password": "bar"}
    )
    project.pyproject.settings["source"] = [{"name": "extra", "url": httpserver.url_for("/simple")}]
    httpserver.expect_request("/simple/demo").respond_with_data("OK")
    response = project.environment.session.get(httpserver.url_for("/simple/demo"))
    assert response.is_success
    assert "Authorization" not in response.request.headers


@pytest.mark.parametrize(
    "url, stored_url, matches",
    [
        (None, "https://example.org/simple", True),
        ("HTTPS://EXAMPLE.org:443/simple/", "https://example.org/simple", True),
        ("https://example.org/%73imple", "https://example.org/simple", True),
        ("https://example.org/项目 team", "https://example.org/%e9%a1%b9%e7%9b%ae%20team", True),
        ("https://example.org/源", "https://example.org/%E6%BA%90", True),
        ("https://example.org/a%2fb", "https://example.org/a%2Fb", True),
        ("https://example.org/a%2Fb", "https://example.org/a/b", False),
        ("https://example.org/a%252Fb", "https://example.org/a%2Fb", False),
        ("https://example.org/Simple", "https://example.org/simple", False),
        ("https://example.org:8443/simple", "https://example.org/simple", False),
        ("https://example.org/?a=b%26c=d", "https://example.org/?a=b&c=d", False),
        ("https://example.org@other.org/simple", "https://example.org/simple", False),
    ],
)
def test_source_url_equivalence_for_credentials(project, mocker, url, stored_url, matches):
    source = {"name": "private"}
    if url is not None:
        source["url"] = url
    project.pyproject.settings["source"] = [source]
    project.global_config["pypi.private.url"] = stored_url
    project.global_config["pypi.private.username"] = "user"
    lookup = mocker.patch("pdm.models.auth.keyring.get_auth_info", return_value=("user", "secret"))

    (index,) = project.get_sources()
    assert index.username == ("user" if matches else None)
    index.populate_keyring_auth()
    assert lookup.called is matches
    assert index.password == ("secret" if matches else None)


@pytest.mark.parametrize("explicit_url", [False, True])
def test_named_global_pypi_source_takes_precedence(project, mocker, explicit_url):
    url = "https://private.example.org/simple"
    source_config = {"name": "pypi"}
    if explicit_url:
        source_config["url"] = url
    project.pyproject.settings["source"] = [source_config]
    project.global_config["pypi.pypi.url"] = url
    project.global_config["pypi.pypi.username"] = "private"
    project.global_config["pypi.password"] = "unrelated"
    project.global_config["pypi.verify_ssl"] = False
    lookup = mocker.patch("pdm.models.auth.keyring.get_auth_info", return_value=("private", "secret"))

    (source,) = project.get_sources()
    assert source.url == url
    assert source.username == "private"
    assert source.password is None
    assert source.verify_ssl is False
    source.populate_keyring_auth()
    lookup.assert_called_once_with("pdm-pypi-pypi", "private")
    assert source.password == "secret"


def test_named_global_pypi_source_uses_matching_flat_credentials(project):
    project.pyproject.settings["source"] = [{"name": "pypi"}]
    project.global_config["pypi.pypi.url"] = "https://private.example.org/simple"
    project.global_config["pypi.url"] = "https://private.example.org/simple/"
    project.global_config["pypi.password"] = "secret"

    (source,) = project.get_sources()
    assert source.url == "https://private.example.org/simple"
    assert source.password == "secret"


@pytest.mark.parametrize("name", ["pypi", "private"])
@pytest.mark.parametrize("origin", ["pyproject.toml", "pdm.toml"])
def test_project_source_ignores_tls_paths(project, name, origin):
    url = "https://example.org/simple"
    fields = {"ca_certs": "ca.pem", "client_cert": "client.pem", "client_key": "client.key"}
    if origin == "pyproject.toml":
        project.pyproject.settings["source"] = [{"name": name, "url": url, **fields}]
    else:
        project.root.joinpath(origin).write_text(
            f'[pypi.{name}]\nurl = "{url}"\n' + "".join(f'{k} = "{v}"\n' for k, v in fields.items())
        )
        project.project_config.reload()
    source = next(s for s in project.sources if s.name == name)
    assert source.url == url
    assert source.ca_certs is source.client_cert is source.client_key is None
    project.global_config[f"pypi.{name}.url"] = url
    for key in fields:
        project.global_config[f"pypi.{name}.{key}"] = f"global-{key}"
    source = next(s for s in project.sources if s.name == name)
    for key in fields:
        assert getattr(source, key) == f"global-{key}"


@pytest.mark.parametrize("origin", ["pyproject.toml", "pdm.toml", "named"])
@pytest.mark.parametrize("matches", [True, False])
def test_pypi_env_credentials_require_trusted_url(project, monkeypatch, origin, matches):
    trusted = "https://private.example.org/simple"
    url = trusted + "/" if matches else "https://other.example.org/simple"
    project.global_config["pypi.url"] = trusted
    if origin == "pyproject.toml":
        project.pyproject.settings["source"] = [{"name": "pypi", "url": url}]
    elif origin == "named":
        project.project_config["pypi.pypi.url"] = url
    else:
        project.project_config["pypi.url"] = url
    monkeypatch.delenv("PDM_PYPI_URL", raising=False)
    monkeypatch.setenv("PDM_PYPI_USERNAME", "user")
    monkeypatch.setenv("PDM_PYPI_PASSWORD", "secret")
    sources = project.sources
    if origin == "pdm.toml":
        sources.append(project.default_source)
    for source in sources:
        assert source.url == url
        assert (source.username, source.password) == (("user", "secret") if matches else (None, None))


def test_pypi_env_credentials_follow_env_url_only(project, monkeypatch):
    url = "https://private.example.org/simple"
    monkeypatch.setenv("PDM_PYPI_URL", url)
    monkeypatch.setenv("PDM_PYPI_USERNAME", "user")
    monkeypatch.setenv("PDM_PYPI_PASSWORD", "secret")
    assert project.default_source.password == "secret"
    assert project.sources[0].password == "secret"
    project.pyproject.settings["source"] = [{"name": "pypi", "url": project.global_config["pypi.url"]}]
    assert project.sources[0].username is project.sources[0].password is None


def test_env_credentials_follow_named_global_pypi_source(project, monkeypatch):
    url = "https://private.example.org/simple"
    project.global_config["pypi.pypi.url"] = url
    monkeypatch.delenv("PDM_PYPI_URL", raising=False)
    monkeypatch.setenv("PDM_PYPI_PASSWORD", "secret")
    for source in (project.default_source, project.sources[0]):
        assert source.url == url
        assert source.password == "secret"


@pytest.mark.parametrize(
    "value", ["./python", "/opt/python", r"C:\Python\python.exe", "python3", "3..11", "3.11\n3.12"]
)
@pytest.mark.parametrize("requires_python", ["", ">=3.10"])
def test_invalid_python_version_file_is_ignored(project, mocker, monkeypatch, value, requires_python):
    monkeypatch.delenv("PDM_PYTHON_VERSION", raising=False)
    project.pyproject.metadata["requires-python"] = requires_python
    (project.root / ".python-version").write_text(value)
    find = mocker.patch.object(project, "find_interpreters", return_value=[mocker.sentinel.python])
    warn = mocker.patch.object(project.core.ui, "warn")

    assert list(project.iter_interpreters()) == [mocker.sentinel.python]
    find.assert_called_once_with(None, None)
    assert ".python-version" in warn.call_args.args[0]


@pytest.mark.parametrize("version", ["3", "3.11", "3.11.9"])
def test_python_version_file_accepts_numeric_versions(project, mocker, monkeypatch, version):
    monkeypatch.delenv("PDM_PYTHON_VERSION", raising=False)
    project.pyproject.metadata.pop("requires-python", None)
    (project.root / ".python-version").write_text(f"# Python version\n\n  {version}  \n")
    find = mocker.patch.object(project, "find_interpreters", return_value=[mocker.sentinel.python])

    list(project.iter_interpreters())
    find.assert_called_once_with(version, None)


def test_python_version_file_respects_explicit_selection(project, mocker, monkeypatch):
    project.pyproject.metadata.pop("requires-python", None)
    (project.root / ".python-version").write_text("./python")
    find = mocker.patch.object(project, "find_interpreters", return_value=[mocker.sentinel.python])
    warn = mocker.patch.object(project.core.ui, "warn")
    monkeypatch.setenv("PDM_PYTHON_VERSION", "3.11")

    list(project.iter_interpreters("./explicit-python"))
    find.assert_called_with("./explicit-python", None)
    list(project.iter_interpreters())
    find.assert_called_with("3.11", None)
    monkeypatch.delenv("PDM_PYTHON_VERSION")
    list(project.iter_interpreters(respect_version_file=False))
    find.assert_called_with(None, None)
    warn.assert_not_called()
