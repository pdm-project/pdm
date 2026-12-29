import json
from pathlib import Path

import pytest


@pytest.fixture
def fresh_project(project, mocker):
    project.project_config["python.use_venv"] = True
    project._saved_python = None
    create = mocker.patch.object(project, "_create_virtualenv", side_effect=AssertionError("unexpected venv creation"))
    yield project
    create.assert_not_called()
    assert not (project.root / ".venv").exists()
    assert not (project.root / ".pdm-python").exists()
    assert not (project.root / "__pypackages__").exists()


@pytest.mark.parametrize(
    "command",
    [
        "info",
        "info --env",
        "info --python",
        "info --packages",
        "list",
        "list --tree",
        "list --resolve",
        "outdated",
        "show demo --name",
        "install --dry-run",
        "update --dry-run",
        "add --dry-run first",
    ],
)
def test_query_without_environment(fresh_project, pdm, local_finder, command):
    pdm(command, obj=fresh_project, strict=True)


def test_show_project_without_environment(fresh_project, pdm):
    result = pdm("show --version", obj=fresh_project, strict=True)
    assert result.stdout.strip() == "0.0.0"


def test_info_where_skips_interpreter_discovery(fresh_project, pdm, mocker):
    discover = mocker.patch.object(fresh_project, "get_environment")
    result = pdm("info --where", obj=fresh_project, strict=True)
    assert result.stdout.strip() == str(fresh_project.root)
    discover.assert_not_called()


def test_uninitialized_environment_does_not_expose_host_packages(fresh_project, pdm):
    result = pdm("info --json", obj=fresh_project, strict=True)
    data = json.loads(result.stdout)
    assert Path(data["python"]["interpreter"]).exists()
    assert data["project"]["pypackages"] == ""
    result = pdm("list --freeze", obj=fresh_project, strict=True)
    assert not result.stdout.strip()


@pytest.mark.parametrize(
    "command",
    [
        "lock --check",
        "lock --check --strict",
        "export --no-hashes",
        "export -f pylock",
        "sync --dry-run",
        "remove --dry-run requests",
    ],
)
@pytest.mark.parametrize("lock_format", ["pdm", "pylock"])
def test_query_with_lockfile(project, pdm, repository, command, mocker, lock_format):
    project.project_config["lock.format"] = lock_format
    project.pyproject.settings["resolution"] = {"lock_inputs": True}
    project.add_dependencies(["requests"])
    pdm("lock", obj=project, strict=True)
    assert project.lockfile.lock_inputs
    project.project_config["python.use_venv"] = True
    project._saved_python = None
    project._python = None
    project.environment = None
    create = mocker.patch.object(project, "_create_virtualenv", side_effect=AssertionError("unexpected venv creation"))
    if command.startswith(("export", "lock")):
        mocker.patch.object(project, "get_environment", side_effect=AssertionError("unexpected environment lookup"))
    result = pdm(command, obj=project, strict=True)
    if command.startswith("export"):
        assert "requests" in result.stdout
    create.assert_not_called()
    assert not (project.root / ".pdm-python").exists()


def test_search_preserves_stale_python(project, pdm, mocker):
    project.project_config["python.use_venv"] = True
    missing = str(project.root / "missing" / "python")
    project._saved_python = missing
    mocker.patch("pdm.models.repositories.pypi.PyPIRepository.search", return_value=[])
    pdm("search requests", obj=project, strict=True)
    assert project._saved_python == missing
    assert not (project.root / ".venv").exists()


def test_read_only_environment_is_scoped_to_one_command(project, pdm):
    project.project_config["python.use_venv"] = True
    project._saved_python = None
    pdm("info", obj=project, strict=True)
    assert not (project.root / ".venv").exists()
    pdm("install --no-self", obj=project, strict=True)
    assert (project.root / ".venv" / "pyvenv.cfg").exists()
    assert project._saved_python


def test_read_only_discovery_reuses_venv_without_saving(project, pdm):
    project.project_config["python.use_venv"] = True
    pdm("venv create", obj=project, strict=True)
    project._saved_python = None
    result = pdm("info --python", obj=project, strict=True)
    assert Path(result.stdout.strip()).parent.parent == project.root / ".venv"
    assert project._saved_python is None


def test_workspace_member_does_not_create_root_environment(project, core, pdm):
    project.pyproject.settings["workspace"] = {"members": ["member"]}
    project.pyproject.write()
    path = project.root / "member"
    path.mkdir()
    (path / "pyproject.toml").write_text('[project]\nname = "member"\nversion = "1.0"\n')
    member = core.create_project(path)
    root = member.workspace_project
    root.project_config["python.use_venv"] = True
    root._saved_python = None
    pdm("list --freeze", obj=member, strict=True)
    assert not (project.root / ".venv").exists()
    assert root._saved_python is None
    assert member._saved_python is None


def test_pep582_info_does_not_create_package_directories(fresh_project, pdm):
    fresh_project.project_config["python.use_venv"] = False
    result = pdm("info --packages", obj=fresh_project, strict=True)
    assert Path(result.stdout.strip()).parent == fresh_project.root / "__pypackages__"


def test_info_does_not_install_missing_python(fresh_project, pdm, mocker):
    fresh_project.project_config["python.auto_install"] = True
    mocker.patch.object(fresh_project, "find_interpreters", return_value=[])
    install = mocker.patch("pdm.cli.commands.python.InstallCommand.install_python")
    result = pdm("info --python", obj=fresh_project, env={"PDM_PYTHON_VERSION": "3.11"})
    assert result.exit_code == 1
    assert "NoPythonVersion" in result.stderr
    install.assert_not_called()
    assert not fresh_project.environment_read_only
